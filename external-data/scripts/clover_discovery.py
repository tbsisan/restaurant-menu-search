"""Clover adapter for shared static discovery; retain every rejected observation."""
from collections import Counter
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit
import time

import requests

from clover_catalog import GIFT_ITEM, CatalogError, CatalogNotReady, extract_catalog
from clover_fulfillment import (CATALOG_ONLY_MODE, FulfillmentError, OrderingUnavailable,
                                ordering_availability, ordering_banner)
from clover_browser_interactions import dismiss_known_blockers
from clover_capture_control import BrowserResponseError
from clover_capture_storage import DISCOVERY_METHOD, archive, fingerprint, rebuild
from menu_capture_storage import atomic_json
from menu_virtualized_discovery import Observation, StopDiscovery, discover_static

POLICY = {'max_observations':61, 'stable_frames':2, 'min_observations':3, 'timeout_s':15}
SETTLE_S = .25
INITIAL_PAYLOAD_TIMEOUT_S = 60
INITIAL_POLL_S = 1.5


def legacy_menu_url(snapshot, source_url):
    """Accept a rendered slug, including Clover's verified merchant ID redirect."""
    if (not isinstance(snapshot, dict) or not isinstance(snapshot.get('url'), str)
            or snapshot.get('ready_state') != 'complete' or snapshot.get('known_blocker') is not None
            or snapshot.get('flight_scripts') != [] or snapshot.get('cards') != []):
        return None
    parts = urlsplit(snapshot['url'])
    if (parts.scheme != 'https' or parts.netloc not in ('www.clover.com','clover.com')
            or parse_qs(parts.query, keep_blank_values=True).get('slug') not in (None,['true'])):
        return None
    if snapshot['url'] != source_url:
        # ID links can resolve to a legacy slug without redirecting to the
        # structured site. Require the legacy page's own menu request to
        # identify the original merchant before using this rendered slug.
        original = urlsplit(source_url)
        requested = re.fullmatch(r'/online-ordering/([A-Za-z0-9_-]+)/?', original.path)
        if (original.scheme != 'https' or original.netloc != parts.netloc or not requested
                or original.query or original.fragment
                or snapshot.get('legacy_menu_merchants') != [requested[1]]):
            return None
    match = re.fullmatch(r'/online-ordering/([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)/?', parts.path)
    ids = snapshot.get('legacy_item_ids')
    # legacy_card_count counts price elements. Some rendered cards have an
    # item ID without a price, and each still needs to pass verify_legacy_menu.
    price_count = snapshot.get('legacy_card_count')
    if (not match or match[1] == 'not-found' or not isinstance(ids,list) or not ids
            or type(price_count) is not int or not 0 < price_count <= len(ids)
            or not all(isinstance(i,str) and i.strip() for i in ids)):
        return None
    if price_count < len(ids):
        merchants = snapshot.get('legacy_menu_merchants')
        if (not isinstance(merchants, list) or len(merchants) != 1
                or not isinstance(merchants[0], str) or not merchants[0].strip()):
            return None
    return 'https://'+match[1]+'.cloveronline.com/menu/all'


def verify_legacy_menu(legacy, capture):
    merchants = legacy.get('legacy_menu_merchants')
    if merchants and merchants != [capture['merchant']['id']]:
        raise CatalogError('Legacy Clover merchant differs from structured storefront')
    placements = Counter(legacy['legacy_item_ids'])
    # Galata Sweets includes a pseudo-card in the old layout. Only discount
    # one when prepare_capture verified the modern gift card and its schema.
    if (placements['giftcard-item'] == 1
            and capture.get('coverage', {}).get('excluded_non_menu_ids') == [GIFT_ITEM]):
        del placements['giftcard-item']
    if placements != Counter(item['item_id'] for item in capture['items']):
        raise CatalogError('Legacy Clover card IDs differ from structured storefront')


def discover_menu(client, tab, expression, output, source_url, *, include_options=True,
                  pacing, label, policy=None, mode=None,on_observation=None):
    policy = {**POLICY, **(policy or {})}
    # Pre-cart bootstrap and standalone catalog_only runs can spend time on the
    # legacy redirect and empty page. An explicit shorter timeout or a mode check
    # gets no extension.
    bootstrap = mode in (None, CATALOG_ONLY_MODE) and policy['timeout_s'] == POLICY['timeout_s']
    allow_unavailable = mode == CATALOG_ONLY_MODE
    recorded_policy = {**policy, 'settle_s':SETTLE_S}
    if bootstrap:
        recorded_policy.update(initial_payload_timeout_s=INITIAL_PAYLOAD_TIMEOUT_S,
                               initial_poll_s=INITIAL_POLL_S)
    started = time.monotonic()
    validation_start = None if bootstrap else started
    legacy = None
    observations, latest = [], {}
    last_snapshot=None;last_artifact=None
    observation_started=False;last_progress={}
    progress_path = Path(str(output)+'.discovery.json')

    def publish(items=None, progress=None):
        nonlocal observation_started,last_progress
        if progress is not None:last_progress=progress
        atomic_json(progress_path, {'schema_version':1, 'method':DISCOVERY_METHOD,
            'source_url':source_url, 'attempt_label':label, 'complete':False,
            'policy':recorded_policy, 'observations':observations,
            'traversal':progress})
        if on_observation is not None and progress and progress.get('phase')=='finished' and progress.get('stop_reason')!='inventory_stable':
            observation_started=True
            on_observation(latest.get('capture'),latest.get('snapshot',last_snapshot),
                latest.get('artifact',last_artifact),progress,False)

    def validation_clock():
        return 0 if validation_start is None else time.monotonic() - validation_start

    def settle():
        if validation_start is not None:
            pacing.pause('static_discovery')
            return
        remaining = started + INITIAL_PAYLOAD_TIMEOUT_S - time.monotonic()
        if remaining <= 0:
            raise StopDiscovery('initial_payload_timeout')
        pacing.sleep(min(INITIAL_POLL_S, remaining))

    def read():
        nonlocal last_snapshot,last_artifact,validation_start,legacy
        options = {}
        if validation_start is None:
            # The REST client's normal read timeout is longer than this window.
            remaining = started + INITIAL_PAYLOAD_TIMEOUT_S - time.monotonic()
            if remaining <= 0:
                raise StopDiscovery('initial_payload_timeout')
            options['timeout'] = remaining
        try:snapshot = client.evaluate(tab, expression, **options)
        except RuntimeError as error:
            raise BrowserResponseError('Camoufox evaluation response was unusable') from error
        received = time.monotonic()
        reference = archive(output,'catalog-snapshot' if on_observation is not None else label+'-snapshot',snapshot)
        last_snapshot,last_artifact=snapshot,reference
        observation = {'number':len(observations)+1, 'artifact':reference, 'status':'received',
                       'elapsed_ms':round((received-started)*1000)}
        observations.append(observation)
        publish()  # Retain evidence before interpreting any source fields.
        if validation_start is None:
            # One deadline spans both hosts. Once any content arrives, even
            # an incomplete catalog, subsequent empty reads cannot reset it.
            if received - started > INITIAL_PAYLOAD_TIMEOUT_S:
                observation.update(status='not_ready',reason='initial_payload_timeout')
                raise StopDiscovery('initial_payload_timeout')
            alternate = legacy_menu_url(snapshot, source_url) if legacy is None else None
            if alternate and getattr(client, 'route_verified', False) is True:
                # Keep the verified route and deadline. This is allowed once,
                # before cart interaction, never during mode verification.
                remaining = started + INITIAL_PAYLOAD_TIMEOUT_S - time.monotonic()
                if remaining <= 0:raise StopDiscovery('initial_payload_timeout')
                legacy = snapshot
                observation.update(status='legacy_storefront', alternate_url=alternate)
                publish()
                client._post(f'/tabs/{tab}/navigate', {'url':alternate}, timeout=remaining)
                return Observation([], {'ready':False, 'reason':'legacy_storefront'})
            if not (isinstance(snapshot,dict) and snapshot.get('flight_scripts') == []
                    and snapshot.get('cards') == [] and snapshot.get('known_blocker') is None):
                validation_start = received
        if isinstance(snapshot,dict) and snapshot.get('known_blocker') is not None:
            observation.update(status='blocker_cleared',dismissed=dismiss_known_blockers(client,tab))
            return Observation([],{'ready':False,'reason':'recognized_blocker_cleared'})
        try:
            banner = ordering_banner(snapshot) if isinstance(snapshot, dict) else None
            if banner and not allow_unavailable:
                # Bind the notice to this merchant even if cards haven't rendered.
                # A legacy handoff must still pass its full inventory comparison.
                if legacy is None:
                    extract_catalog(snapshot.get('flight_scripts'), snapshot.get('url'), source_url)
                else:
                    verify_legacy_menu(legacy, rebuild(snapshot, source_url, include_options))
                latest.clear()  # retain the banner observation, never a prior open cart
                observation.update(status='ordering_unavailable', reason=banner)
                raise StopDiscovery('ordering_unavailable')
            capture = rebuild(snapshot, source_url, include_options)
            if legacy is not None:verify_legacy_menu(legacy, capture)
            if mode == CATALOG_ONLY_MODE:
                if capture['fulfillment'].get('verified') is True:
                    raise FulfillmentError('Clover catalog_only capture requires an unverified cart-free session')
            elif mode is not None and not (capture['fulfillment'].get('verified') is True and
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
            settle=settle, clock=validation_clock, browser_errors=(requests.RequestException,))
    except KeyboardInterrupt:
        # SIGINT may arrive immediately after a durable progress write, while
        # the shared loop is still inside its publisher. Do not replay a
        # history callback which already started committing.
        if on_observation is not None and not observation_started:
            on_observation(latest.get('capture'),latest.get('snapshot',last_snapshot),
                latest.get('artifact',last_artifact),{**last_progress,'stop_reason':'interrupted'},False)
        raise
    if result.error is not None:raise result.error
    if result.progress['stop_reason'] == 'ordering_unavailable':
        raise OrderingUnavailable(ordering_banner(last_snapshot), last_snapshot)
    if result.progress['stop_reason'] != 'inventory_stable':
        raise CatalogNotReady('Clover catalog did not become ready: '+result.progress['stop_reason'])
    # Shared discovery accumulates historical items. Publish the latest complete
    # snapshot, never that union (which can contain items removed during load).
    proof = {'schema_version':1, 'method':DISCOVERY_METHOD, 'source_url':source_url,
        'options_captured':include_options, 'policy':recorded_policy,
        'traversal':result.progress, 'observations':observations}
    capture = latest['capture']
    if mode == CATALOG_ONLY_MODE:
        capture['ordering_availability'] = ordering_availability(latest['snapshot'], capture['merchant']['id'])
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
