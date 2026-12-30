#!/usr/bin/env python3
"""Capture Clover's embedded menu and options through official Camoufox REST.

Start camoufox-rest --headful and configure
CAMOUFOX_PROXY_HOST/PORT/USERNAME/PASSWORD. Browser egress is verified before
restaurant navigation. Full captures, including --no-options, require a proxy.

Items, categories, modifier rules and paid choices come from the initial Next.js
Flight catalog. One temporary item exposes Clover's mode selector; it is removed
afterward. There are no per-item option requests or menu traversal batches.
The catalog is bound to the merchant and checked against rendered cards. A
missing, mismatched or unsupported catalog fails without a DOM/JSON-LD fallback.
See external-data/menu-scraping/clover-scraper.md for usage and limitations.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import re
from pathlib import Path
import sys
import uuid
from zoneinfo import ZoneInfo

import requests

from camoufox_rest_client import CamoufoxRestClient, ProxyVerificationError
from clover_catalog import CatalogError, UnsupportedCatalogError
from clover_browser_interactions import BLOCKER_PROBE_JS
from clover_fulfillment import ALL_MODES, CATALOG_ONLY_MODE, STATE_JS, MODES, FulfillmentError, OrderingUnavailable, listed_service_hours
from restaurant_ordering_availability import hours_observation, mark_temporary_closure
from clover_order_mode import select_order_mode
from clover_capture_control import BackendError, BrowserResponseError, MAX_ATTEMPTS, classify, pacer
from clover_capture_storage import (archive, read_clover_capture, seal_runtime_capture, validate_inventory_proof)
from clover_discovery import discover_menu
import clover_observation_history as observations
from menu_capture_control import run_capture
from menu_browser_interactions import InteractionError
from menu_capture_storage import CheckpointError, atomic_json, atomic_write, capture_lock, load_checkpoint
from scrape_network_policy import require_capture_proxy

SNAPSHOT_JS = r'''(() => ({
  url: location.href,
  ready_state: document.readyState,
  title: document.title.slice(0, 200),
  // Compare every legacy placement to the structured storefront before
  // trusting a same-slug handoff. Never infer modifier data from these cards.
  legacy_card_count: document.querySelectorAll('[data-testid="card"] [data-testid="card-item-price"]').length,
  legacy_item_ids: [...document.querySelectorAll('[data-testid="card"]')].map(card=>card.id),
  // Keep legacy notices separate from the modern fulfillment selector.
  legacy_disabled: (() => {
    const banner=document.querySelector('[data-testid="closed-business-banner"]');
    if (!banner?.checkVisibility({visibilityProperty:true,opacityProperty:true})) return null;
    return {notice:banner.innerText.trim(),
            name:document.querySelector('h1[data-testid="business-name"]')?.innerText.trim()};
  })(),
  legacy_menu_merchants: [...new Set(performance.getEntriesByType('resource').map(entry=>{
    if (!entry.name.startsWith(location.origin + '/oloservice/v1/merchants/')) return null;
    return new URL(entry.name).pathname.match(/^\/oloservice\/v1\/merchants\/([A-Za-z0-9_-]+)\/menu$/)?.[1];
  }).filter(Boolean))],
  known_blocker: __BLOCKER_PROBE__,
  fulfillment_state: __FULFILLMENT_STATE__,
  flight_scripts: [...document.scripts].filter(s => !s.src &&
    /\b(?:self|window|globalThis)\.__next_f\.push\s*\(/.test(s.textContent)).map(s => s.textContent),
  // Image Focused places item-name on the link and product-card-name on
  // its heading. Count a link with a Description Focused child only once.
  cards: [...document.querySelectorAll(
    '[data-testid="single-product"], a[id^="item-card-"][data-testid="item-name"]:not(:has([data-testid="single-product"]))'
  )].map(card => ({
    href: card.closest('a')?.getAttribute('href') ?? null,
    name: card.querySelector(card.matches('a[data-testid="item-name"]')
      ? '[data-testid="product-card-name"]' : '[data-testid="item-name"]')?.textContent.trim() ?? null,
    price: card.querySelector('[data-testid="product-price"]')?.textContent.trim() ?? null
  }))
}))()'''.replace('__BLOCKER_PROBE__', BLOCKER_PROBE_JS).replace('__FULFILLMENT_STATE__',STATE_JS)


def wait_for_catalog(client, tab_id, source_url, *, output, include_options=True,
                     timeout_s=15, pacing=None, label='standalone', policy=None, mode=None,on_observation=None):
    """Bounded, durable static discovery; require a stable validated inventory."""
    return discover_menu(client, tab_id, SNAPSHOT_JS, output, source_url,
        include_options=include_options, pacing=pacing if pacing is not None else pacer(),
        label=label, policy={'timeout_s':timeout_s, **(policy or {})},mode=mode,on_observation=on_observation)


def save_capture(output, capture, snapshot):
    """Legacy single-observation writer, for recovery of old saved snapshots.

    This helper does not certify runtime completion. New jobs use run_capture.
    """
    output = Path(output)
    content = (json.dumps(snapshot, indent=2, ensure_ascii=False, allow_nan=False)+'\n').encode()
    digest = hashlib.sha256(content).hexdigest()
    artifact = output.with_name(output.stem+'.flight-'+digest[:16]+'.json')
    capture['raw_artifact'] = atomic_write(artifact, content)
    atomic_json(output, capture)


def scrape(args: argparse.Namespace) -> None:
    client = CamoufoxRestClient(args.server, args.user)
    require_capture_proxy(client.proxy, 'Clover full capture')
    mode=getattr(args,'order_mode','pickup')
    if mode not in ALL_MODES:raise ValueError('Clover capture requires pickup, delivery, or catalog_only')
    output = Path(args.output)
    report_path = Path(str(output)+'.attempts.json')
    progress_path = Path(str(output)+'.discovery.json')
    run_id, pacing = getattr(args, 'run_id', None) or uuid.uuid4().hex, pacer()
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', run_id):raise ValueError('Invalid Clover run ID')
    tab_id, number, diagnostics = None, 0, []
    latest_observation=None
    known_errors = (CatalogError, ProxyVerificationError, BackendError,
                    BrowserResponseError, InteractionError, requests.RequestException)

    def close_owned():
        nonlocal tab_id
        if tab_id is not None:
            client.close_tab(tab_id)
            tab_id = None

    def attempt():
        nonlocal tab_id, number
        number += 1
        label = run_id+'-attempt-'+str(number)
        discovery_started = False
        try:
            if not client.health():
                raise BackendError('Camoufox REST backend official-camoufox is required')
            try:
                tab_id = client.open_tab(args.url, args.latitude, args.longitude, args.timezone)
            except ProxyVerificationError:
                raise
            except RuntimeError as error:
                raise BrowserResponseError('Camoufox could not open the browser tab') from error
            if client.route_verified is not True:
                raise ProxyVerificationError('Clover browser proxy egress was not verified')
            discovery_started = True
            if mode == CATALOG_ONLY_MODE:
                capture, _ = wait_for_catalog(client, tab_id, args.url, output=output,
                    include_options=not args.no_options, pacing=pacing, label=label, mode=mode,
                    on_observation=observer(label))
            else:
                with select_order_mode(client,tab_id,mode,args.url,output,label=label,pacing=pacing,
                                       delivery_address=getattr(args,'delivery_address',None),
                                       on_observation=observer(label+'-bootstrap')):
                    capture, _ = wait_for_catalog(client, tab_id, args.url, output=output,
                        include_options=not args.no_options, pacing=pacing, label=label,mode=mode,
                        on_observation=observer(label))
            capture.update(capture_backend='official-camoufox', proxy_verified=True)
            seal_runtime_capture(capture, output, run_id, order_mode=mode if mode == CATALOG_ONLY_MODE else None)
            validate_inventory_proof(capture, source_url=args.url)
            value = {'document':capture, 'diagnostic':{'outcome':'success',
                'kind':'validated_catalog', 'retryable':False, 'catalog_complete':True,
                'complete':capture['complete'], 'completion_scope':'catalog'}}
        except known_errors as error:
            value = {'error':error, 'diagnostic':classify(error)}
            if isinstance(error, OrderingUnavailable):
                if mode=='pickup' and args.no_options and getattr(args,'keep_unavailable_menu',False):
                    # Stay on the already verified storefront. No service
                    # selection or item interaction is needed for this catalog.
                    dest=output.with_suffix('.unavailable.json')
                    observations.prepare_history(dest,args.url,CATALOG_ONLY_MODE)
                    try:
                        catalog,_=wait_for_catalog(client,tab_id,args.url,output=dest,
                            include_options=False,pacing=pacing,label=label,mode=CATALOG_ONLY_MODE,
                            on_observation=observations.observer(dest,args.url,CATALOG_ONLY_MODE,
                                args.timezone,run_id=run_id,label=label))
                        if catalog['ordering_availability'].get('banner')!=str(error):
                            raise FulfillmentError('Clover ordering notice changed')
                        catalog.update(capture_backend='official-camoufox',proxy_verified=True)
                        seal_runtime_capture(catalog,dest,run_id,order_mode=CATALOG_ONLY_MODE)
                        validate_inventory_proof(catalog,source_url=args.url)
                        atomic_json(dest,catalog)
                    except known_errors as failure:
                        value['diagnostic']['unavailable_menu_error']=classify(failure)['kind']
                specs = listed_service_hours(error.snapshot, mode)
                if specs:
                    diagnostic = value['diagnostic']
                    observed = datetime.fromisoformat(diagnostic['observed_at']).astimezone(ZoneInfo(args.timezone))
                    diagnostic['availability'] = 'not_accepting_orders'
                    mark_temporary_closure(diagnostic, hours_observation(specs, observed, 'clover_'+mode+'_hours'))
        progress = load_checkpoint(progress_path) if discovery_started else None
        if progress is not None and str(progress.get('attempt_label','')).startswith(label):
            value['diagnostic']['evidence'] = archive(output, label+'-discovery', progress)
        return value

    def report(status, attempts, **extra):
        atomic_json(report_path, {'schema_version':1, 'run_id':run_id, 'source_url':args.url,
            'status':status, 'order_mode':mode,'completion_scope':'catalog', 'attempts':attempts,
            **({'observation':latest_observation} if latest_observation else {}),**extra})

    def observer(label):
        record=observations.observer(output,args.url,mode,args.timezone,run_id=run_id,label=label)
        def committed(*values):
            nonlocal latest_observation
            latest_observation=record(*values)
            report('running',diagnostics)
            return latest_observation
        return committed

    def checkpoint(value, attempts):
        nonlocal diagnostics
        diagnostics = attempts
        report('validated' if 'document' in value else 'failed_attempt', attempts)
        if 'document' in value:
            validate_inventory_proof(value['document'], source_url=args.url)
            atomic_json(output, value['document'])

    def recover(diagnostic):
        close_owned()  # The shared controller has already checkpointed failure.
        return True

    with capture_lock(Path(str(output)+'.lock')):
        previous=read_clover_capture(output, source_url=args.url)
        if previous:
            prev_mode = ((previous.get('capture_run') or {}).get('order_mode')
                         or (previous['fulfillment']['mode'] if previous.get('fulfillment',{}).get('verified') is True else None))
            if prev_mode and prev_mode != mode:
                raise ValueError('Existing Clover capture has another mode; use separate output paths')
        ZoneInfo(args.timezone)
        observations.prepare_history(output,args.url,mode,previous)
        try:
            report('running',[])
            result = run_capture(attempt, lambda value:value['diagnostic'], checkpoint,
                max_attempts=MAX_ATTEMPTS, pacing=pacing, recover=recover)
            unavailable = isinstance(result.value.get('error'), OrderingUnavailable)
            report('ordering_unavailable' if unavailable else result.stop_reason, result.attempts)
            if 'error' in result.value:raise result.value['error']
            capture = result.value['document']
        except BaseException as error:
            # Never recover after a storage/programming failure or interruption.
            if not isinstance(error, known_errors):
                try:report('interrupted' if isinstance(error, KeyboardInterrupt) else 'aborted',
                           diagnostics, error_type=type(error).__name__)
                except OSError:pass
            raise
        finally:close_owned()
    counts = capture['coverage']
    if mode == CATALOG_ONLY_MODE:
        avail = (capture.get('ordering_availability') or {}).get('status', 'unknown')
        print(f"Wrote {args.output} ({counts['unique_items']} unique items, "
              f"{counts['card_occurrences']} category occurrences, {counts['groups']} modifier groups, "
              f"{counts['choices']} choices; mode={mode}, verified=False, availability={avail}; "
              f"options_captured={capture['options_captured']})")
    else:
        print(f"Wrote {args.output} ({counts['unique_items']} unique items, "
              f"{counts['card_occurrences']} category occurrences, {counts['groups']} modifier groups, "
              f"{counts['choices']} choices; mode={mode}, verified=True; options_captured={capture['options_captured']})")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('url', help='Clover merchant menu or legacy online-ordering URL')
    parser.add_argument('output', type=Path)
    parser.add_argument('--latitude', type=float, default=42.197513)
    parser.add_argument('--longitude', type=float, default=-83.269677)
    parser.add_argument('--timezone', default='America/Detroit')
    parser.add_argument('--server', default='http://localhost:9377', help='official Camoufox REST service URL')
    parser.add_argument('--user', default='clover-camoufox', help='fresh Camoufox REST profile id')
    parser.add_argument('--run-id', help='worker correlation ID; generated when omitted')
    parser.add_argument('--order-mode',choices=ALL_MODES,default='pickup',help='verified fulfillment mode (pickup/delivery) or explicit catalog_only (default: pickup)')
    parser.add_argument('--delivery-address',help='optional delivery address override; otherwise use a nearby public restaurant address')
    parser.add_argument('--keep-unavailable-menu',action='store_true',
                        help='with --no-options pickup, preserve a disabled storefront catalog separately')
    parser.add_argument('--no-options', action='store_true',
                        help='omit normalized option groups; embedded raw catalog remains saved; still requires a proxy')
    args = parser.parse_args()
    try:scrape(args)
    except UnsupportedCatalogError as error:
        print('Unsupported Clover menu: '+str(error), file=sys.stderr)
        raise SystemExit(4)
    except ProxyVerificationError:
        print('Clover proxy verification failed; target capture refused', file=sys.stderr)
        raise SystemExit(5)
    except OrderingUnavailable as error:
        print('Clover ordering_unavailable: '+str(error), file=sys.stderr)
        raise SystemExit(2)
    except (CatalogError, BackendError, BrowserResponseError, InteractionError, requests.RequestException) as error:
        print('Clover capture failed: '+classify(error)['kind']+'; inspect '+str(args.output)+'.attempts.json',
              file=sys.stderr)
        raise SystemExit(2)
    except (CheckpointError, OSError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(3)


if __name__ == '__main__':
    main()
