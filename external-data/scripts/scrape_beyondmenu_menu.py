#!/usr/bin/env python3
"""Capture BeyondMenu's initial server HTML through official Camoufox REST.

Requires the maintained service in ~/Projects/camoufox-rest and complete
CAMOUFOX_PROXY_HOST/PORT/USERNAME/PASSWORD. The shared client verifies browser
egress before restaurant navigation. Native humanized clicks dismiss the
recognized closed-now dialog with bounded verification.

One extra same-session document GET obtains server HTML (REST has no original
navigation-body endpoint). Stable item/category IDs, names, descriptions and
prices are parsed from that response. Browser DOM reads verify restaurant
identity, all category/index/item memberships and fields, and supply actual
computed visibility, including hidden sections. No scrolling or item opening.

Shared static discovery requires a stable, complete source/rendered inventory.
Empty, wrong-restaurant, ambiguous or mismatched inventories stop publication;
source and observation artifacts remain inspectable. Inventory completeness is
scoped to the served document, not menus absent from that source.
Options use same-session ASP.NET item/size requests, with absolute size prices
separate from additive modifier charges. Pickup is the default; delivery must
be explicitly requested. Committed mode, accepted address and order time are
verified for the catalog and every option request, then rechecked in server
HTML. Each mode writes to its own output directory.
See external-data/menu-scraping/beyondmenu-scraper.md.
"""

from __future__ import annotations

import argparse
import random
import sys
import time
import uuid
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any

import requests

from camoufox_rest_client import CamoufoxRestClient, ProxyVerificationError
from beyondmenu_catalog import CatalogError, restaurant_id
from beyondmenu_discovery import discover_catalog,verify_server_context
from beyondmenu_fulfillment import (MODES, ORDERING_NOTICE_JS, PUBLIC_STATE_JS, OrderingUnavailable,
                                    mode_path, select_order_mode, verify_context)
from beyondmenu_options_api import capture_options
from menu_capture_control import Pacing
from menu_capture_storage import CaptureLockedError, CheckpointError, atomic_json, capture_lock
from beyondmenu_capture_storage import dated_context, lock_path, read_requests, read_work, save_work, seal_capture
from beyondmenu_capture_control import (BackendError, BrowserRequestError, DELAYS, MAX_OPEN_ATTEMPTS,
                                        OPTIONS_REQUEST_DELAY, classify, execute)
import beyondmenu_observation_history as observations
from datetime import datetime, timezone
from menu_browser_interactions import InteractionError, dismiss_blockers
from scrape_network_policy import require_capture_proxy

# Presence alone is not dismissal state: the modal stays in the DOM with
# display:none once handled.
MODAL_STATE_JS = r"""
(function() {
  var root = document.querySelector('.oocnp-root');
  if (!root) { return {present: false, visible: false}; }
  function visible(el) {
    if (!el) { return false; }
    var style = window.getComputedStyle(el), rect = el.getBoundingClientRect();
    return style.display !== 'none' && style.visibility !== 'hidden'
      && style.visibility !== 'collapse' && rect.width > 0 && rect.height > 0;
  }
  var orderAhead = root.querySelector('#cph_onlineOrderingClosedNowPopupCtrl_hlOrderAhead');
  var close = root.querySelector('.oocnp-title-close');
  return {
    present: true,
    visible: visible(root),
    ordering_notice: __NOTICE__,
    heading: (root.querySelector('.oocnp-header-text') || {}).textContent || null,
    has_order_ahead: visible(orderAhead) && !orderAhead.disabled && orderAhead.getAttribute('aria-disabled') !== 'true',
    has_close: visible(close) && !close.disabled && close.getAttribute('aria-disabled') !== 'true'
  };
})()
""".strip().replace('__NOTICE__', ORDERING_NOTICE_JS)


# Interpretation that travels with the data, kept separate from the mechanical
# `is_displayed` flag so a consumer can tell an observation from an inference.
HIDDEN_ITEMS_NOTE = {
    "status": "UNCONFIRMED",
    "interpretation": (
        "Hidden sections are most likely real menu items that are time-gated "
        "rather than unavailable or discontinued. They ship in the markup with "
        "complete names, descriptions and prices, and the section names "
        "themselves describe serving windows or lead-time formats (lunch "
        "specials, party trays). They are hidden outside those windows."
    ),
    "do_not_conclude": (
        "Absence from the displayed menu is NOT evidence the restaurant stopped "
        "selling these items. Do not report them as removed, discontinued or "
        "unavailable on the strength of one capture."
    ),
    "how_to_confirm": (
        "Re-scrape inside the serving window - for a lunch group, a weekday "
        "around 12:00 local - and check whether the same sections flip to "
        "is_displayed: true. Comparing two captures at different hours settles "
        "it. A group that stays hidden across both is worth a closer look."
    ),
    "pricing_caution": (
        "Hidden tiers can price the same dish differently from the visible one. "
        "At Lucky Dragon the lunch combination plates are a flat $9.20 against "
        "$11.80 for the dinner equivalents - $2.60 apart across 32 shared "
        "dishes, none identical. Match on the section tier, never on name "
        "alone."
    ),
}



def human_delay(min_s: float = 1.0, max_s: float = 2.6) -> None:
    time.sleep(random.uniform(min_s, max_s))


def dismiss_closed_now_modal(client: CamoufoxRestClient, tab_id: str) -> dict[str, Any]:
    """Dismiss the after-hours "Online ordering is closed now" dialog.

    Prefers "I plan on ordering ahead", which is the intent that matches reading
    a menu; falls back to the close button when the restaurant does not offer
    order-ahead. Returns a record of what was seen and done so the artifact can
    state it rather than leaving it to be inferred.
    """
    def read_state():
        state = client.evaluate(tab_id, MODAL_STATE_JS)
        if (not isinstance(state, dict) or type(state.get("present")) is not bool
                or type(state.get("visible")) is not bool
                or (state["visible"] and not state["present"])):
            raise InteractionError("Cannot inspect BeyondMenu closed-now dialog")
        return state

    state = read_state()
    # Leave disabled ordering notices intact for the branch-checked
    # fulfillment step. Only the ordinary after-hours prompt is dismissible.
    if not state["visible"] or state.get("ordering_notice"):
        return {"seen": False}

    heading = " ".join(str(state.get("heading") or "").split())
    if (heading.casefold() != "online ordering is closed now"
            or type(state.get("has_order_ahead")) is not bool
            or type(state.get("has_close")) is not bool):
        raise InteractionError("Unrecognized BeyondMenu closed-now dialog")
    if state["has_order_ahead"]:
        action = "order_ahead"
        selector = ".oocnp-root #cph_onlineOrderingClosedNowPopupCtrl_hlOrderAhead"
    elif state["has_close"]:
        action = "close_button"
        selector = ".oocnp-root .oocnp-title-close"
    else:
        raise InteractionError("BeyondMenu closed-now dialog has no usable dismissal control")

    blocker = {"kind": "beyondmenu_closed_now", "selector": selector}
    # Keep this identity until the ROOT is hidden/removed. A control change
    # alone is not dismissal, and a failed click never triggers another button.
    dismiss_blockers(client, tab_id,
                     lambda: blocker if read_state()["visible"] else None,
                     max_actions=1, before_click=lambda _: human_delay(1.4, 3.0))
    return {
        "seen": True,
        "heading": heading or None,
        "action": action,
        "dismissed": True,
        "order_ahead_offered": bool(state.get("has_order_ahead")),
    }


def scrape(args: argparse.Namespace) -> None:
    client = CamoufoxRestClient(args.server, args.user)
    require_capture_proxy(client.proxy, "BeyondMenu full capture")
    restaurant_id(args.url)
    mode=getattr(args,'order_mode','pickup')
    args.output=mode_path(args.output,mode)
    if type(getattr(args,'detail_limit',0)) is not int or getattr(args,'detail_limit',0)<0:
        raise ValueError('Detail limit must be nonnegative')
    if not 1<=getattr(args,'max_detail_attempts',2)<=5:raise ValueError('Detail attempts must be 1–5')
    if getattr(args,'per_category',None) is not None and args.per_category<1:raise ValueError('Per-category count must be positive')
    import math
    for field in ('mean_per_category','detail_max_age_hours'):
        value=getattr(args,field,None)
        if value is not None and (not math.isfinite(value) or value<=0):raise ValueError(field+' must be finite and positive')
    tf=getattr(args,'target_fraction',None)
    if tf is not None and (not math.isfinite(tf) or not (0<tf<=1.0)):raise ValueError('target_fraction must be in (0, 1]')
    mpc=getattr(args,'max_per_category',None)
    if mpc is not None and mpc<1:raise ValueError('max_per_category must be positive')
    ovr=getattr(args,'overlap_rate',0.0) or 0.0
    if not math.isfinite(ovr) or not (0.0<=ovr<=1.0):raise ValueError('overlap_rate must be in [0, 1]')
    if sum(v is not None for v in (getattr(args,'per_category',None),getattr(args,'mean_per_category',None),tf))>1:
        raise ValueError('Choose a category count, mean, or target fraction')
    configured=Pacing({'options':getattr(args,'options_delay',OPTIONS_REQUEST_DELAY), 'retry':getattr(args,'retry_delay',DELAYS['retry'])})
    configured.draw('options');configured.draw('retry')
    args.run_id=getattr(args,'run_id',None) or uuid.uuid4().hex
    with capture_lock(lock_path(args.output)):
        work=read_work(args.output,args.url,mode)
        read_requests(args.output)
        ZoneInfo(args.timezone)
        observations.prepare_history(args.output,args.url,mode,work)
        report={'schema_version':1,'run_id':args.run_id,'source_url':args.url,'order_mode':mode,
                'status':'running','started_at':datetime.now(timezone.utc).isoformat()}
        atomic_json(Path(str(args.output)+'.attempts.json'),report)
        try:
            _scrape(args,client,work)
        except BaseException as error:
            if isinstance(error,CheckpointError):diagnostic={'kind':'checkpoint_invalid','error_type':type(error).__name__}
            elif isinstance(error,requests.RequestException):diagnostic=classify(error,'worker')
            elif isinstance(error,OSError):diagnostic={'kind':'local_storage_error','error_type':type(error).__name__}
            else:
                try:diagnostic=classify(error,'worker')
                except TypeError:diagnostic={'kind':'interrupted' if isinstance(error,KeyboardInterrupt) else 'worker_error','error_type':type(error).__name__}
            report.update(status='interrupted' if isinstance(error,KeyboardInterrupt) else 'failed',diagnostic=diagnostic)
            raise
        else:
            report.update(status='success',capture_receipt=work['last_capture'])
        finally:
            if work.get('observation'):report['observation']=work['observation']
            report['finished_at']=datetime.now(timezone.utc).isoformat()
            atomic_json(Path(str(args.output)+'.attempts.json'),report)


def _scrape(args,client,work):
    started_at=datetime.now(timezone.utc).isoformat()
    mode=work['order_mode']
    work.pop('error_type',None)
    run_id=args.run_id
    def observer(label):
        record=observations.observer(args.output,args.url,mode,args.timezone,run_id=run_id,label=label)
        def committed(*values):
            pointer=record(*values)
            work.update(observation=pointer,observation_run_id=run_id)
            save_work(args.output,work)
            return pointer
        return committed
    def stage(phase,operation,*,max_attempts=2,delay=DELAYS['retry']):
        record={'phase':phase,'run_id':run_id,'attempts':[]}
        work['stages'].append(record)
        work.update(status='running',current_phase=phase,run_id=run_id)
        save_work(args.output,work)
        def checkpoint(packet,attempts):
            record['attempts']=attempts
            work['status']='failed' if 'error' in packet else 'running'
            save_work(args.output,work)
        return execute(operation,checkpoint,phase=phase,max_attempts=max_attempts,pacing=Pacing({'retry':delay}))
    def backend():
        if not client.health():raise BackendError('Camoufox REST backend official-camoufox is required')
    stage('backend',backend,max_attempts=1)
    tab_id = None
    try:
        tab_id=stage('open',lambda:client.open_tab(args.url,args.latitude,args.longitude,args.timezone),
            max_attempts=MAX_OPEN_ATTEMPTS,delay=DELAYS['open_retry'])
        if client.route_verified is not True:
            raise ProxyVerificationError("BeyondMenu browser proxy egress was not verified")
        modal = {"seen": False}
        def clear_blocker():
            nonlocal modal
            try:observed=dismiss_closed_now_modal(client,tab_id)
            except requests.RequestException as error:
                # This callback also runs inside catalog readiness. Do not
                # reclassify an ambiguous native action as a retryable GET.
                raise InteractionError('BeyondMenu blocker interaction could not be verified') from error
            if observed.get("seen"):
                modal = observed
        stage('blocker',clear_blocker,max_attempts=1)
        try:
            fulfillment=dated_context(stage('fulfillment',lambda:select_order_mode(client,tab_id,mode,args.url,args.output,
                delivery_address=getattr(args,'delivery_address',None),timezone=args.timezone),max_attempts=1))
        except OrderingUnavailable as notice:
            if mode=='pickup' and args.no_options and getattr(args,'keep_unavailable_menu',False):
                # Keep the pickup failure and its checkpoint intact. The shallow
                # reader independently replays the source and stable DOM evidence.
                dest=args.output.with_suffix('.unavailable.json')
                try:
                    menu=discover_catalog(client,tab_id,args.url,dest)
                except (CatalogError, BrowserRequestError, InteractionError, requests.RequestException) as failure:
                    notice.menu_error=classify(failure,'catalog')['kind']
                else:
                    menu.update(source_url=args.url,order_mode='catalog_only',order_mode_verified=False,
                                options_captured=False,ordering_notice=str(notice))
                    seal_capture(menu,dest,run_id,started_at=started_at)
                    atomic_json(dest,menu)
            raise
        capture=stage('catalog',lambda:discover_catalog(client,tab_id,args.url,args.output,before_read=clear_blocker,fulfillment=fulfillment,
            on_observation=observer('initial')))
        capture['source_url']=args.url
        work['current_inventory']=observations.archive_capture(args.output,
            {**capture,'source_url':args.url,'fulfillment':fulfillment})
        work['inventory_run_id']=run_id
        save_work(args.output,work)
        def restore_context():
            clear_blocker()
            verify_context(client.evaluate(tab_id,PUBLIC_STATE_JS),fulfillment)
            # A fresh document retains committed settings but its editor's
            # hidden fields start blank. Populate them through verified native
            # settings, then demand exactly the original public context.
            restored=select_order_mode(client,tab_id,mode,args.url,args.output,
                delivery_address=fulfillment['signature']['delivery_address'],timezone=args.timezone)
            verify_context(restored['state'],fulfillment)
        if not getattr(args,'no_options',False):
            capture=capture_options(client,tab_id,capture,args.url,args.output,
                item_ids=getattr(args,'item_ids',None),limit=getattr(args,'detail_limit',0),
                pacing=Pacing({'options_request':getattr(args,'options_delay',OPTIONS_REQUEST_DELAY)}),fulfillment=fulfillment,work=work,
                max_attempts=getattr(args,'max_detail_attempts',2),retry_delay=getattr(args,'retry_delay',DELAYS['retry']),
                per_category=getattr(args,'per_category',None),sample_seed=getattr(args,'sample_seed',0),restore_context=restore_context,
                mean_per_category=getattr(args,'mean_per_category',None),
                target_fraction=getattr(args,'target_fraction',None),
                max_per_category=getattr(args,'max_per_category',None),
                overlap_rate=getattr(args,'overlap_rate',0.0) or 0.0,
                max_age_hours=getattr(args,'detail_max_age_hours',None),
                observation_factory=observer)
        final_context=stage('final_context',lambda:verify_server_context(client,tab_id,fulfillment,args.output,
            catalog_capture=capture,on_observation=observer('final_changed')))
        fulfillment={**fulfillment,'server_document_verified':True,'final_context':final_context}
        atomic_json(Path(str(args.output)+'.fulfillment.json'),fulfillment)
        capture.update(fulfillment=fulfillment,order_mode=mode,order_mode_verified=True)
        capture['completion']['fulfillment_complete']=True
        capture['complete']=capture['completion']['inventory_complete'] and capture.get('options_complete') is True
    except BaseException as error:
        work.update(status='interrupted' if isinstance(error,KeyboardInterrupt) else 'failed',error_type=type(error).__name__)
        save_work(args.output,work)
        raise
    finally:
        if tab_id is not None:
            client.close_tab(tab_id)

    items = capture['result']
    displayed = [i for i in items if i.get("is_displayed")]
    hidden = [i for i in items if not i.get("is_displayed")]
    hidden_sections = sorted({i["section"] for i in hidden if i.get("section")})

    output = {
        **capture,
        "schema_version": 5,
        "capture_backend": "official-camoufox",
        "proxy_verified": True,
        "order_mode": mode,
        "order_mode_verified": True,
        "source_url": args.url,
        # Point-in-time: which groups are on display depends on the serving
        # window, so a scrape at another hour may show a different set.
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "displayed_item_count": len(displayed),
        "hidden_item_count": len(hidden),
        "hidden_sections": hidden_sections,
        "hidden_items_note": HIDDEN_ITEMS_NOTE if hidden else None,
        # Per-item status distinguishes unvisited details from optionless items.
        "options_captured": capture.get('options_captured',False),
        "options_complete": capture.get('options_complete',False),
        "options_capture_status": capture.get('options_capture_status','not_requested'),
        "closed_now_modal": modal,
        "result": items,
    }
    work['status']='complete' if output['complete'] else 'partial'
    work['current_phase']='validated'
    seal_capture(output,args.output,run_id,started_at=started_at)
    work['last_capture']=observations.archive_capture(args.output,output,'capture-'+run_id)
    save_work(args.output,work)
    atomic_json(args.output,output)

    sections = len({i["section"] for i in displayed if i.get("section")})
    priced = sum(1 for i in displayed if i.get("price"))
    note = ""
    if modal.get("seen"):
        note = (f"; closed-now modal {'dismissed via ' + str(modal.get('action')) if modal.get('dismissed') else 'NOT DISMISSED'}")
    hidden_note = ""
    if hidden:
        hidden_note = (f"; {len(hidden)} items HIDDEN in "
                       f"{len(hidden_sections)} sections ({', '.join(hidden_sections)})")
    options_note=('options '+capture.get('options_capture_status','not requested'))
    print(f"Wrote {args.output} ({sections} displayed sections, {len(displayed)} displayed items, "
          f"{priced} priced{hidden_note}; {options_note}{note})")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("url", help="BeyondMenu restaurant page, e.g. https://www.beyondmenu.com/<id>/<city>/<slug>.aspx")
    parser.add_argument("output", type=Path)
    parser.add_argument("--latitude", type=float, default=42.197513)
    parser.add_argument("--longitude", type=float, default=-83.269677)
    parser.add_argument("--timezone", default="America/Detroit")
    parser.add_argument("--server", default="http://localhost:9377", help="official Camoufox REST service URL")
    parser.add_argument("--user", default="beyondmenu-camoufox-rest-" + uuid.uuid4().hex[:12],
                        help="Camoufox REST profile id (default: a fresh run-specific profile)")
    parser.add_argument('--max-detail-attempts',type=int,default=2,help='bounded attempts per detail item (1–5; default: 2)')
    parser.add_argument('--retry-delay',nargs=2,type=float,default=DELAYS['retry'],metavar=('MIN','MAX'))
    parser.add_argument('--per-category',type=int,help='sample this many uncaptured items per category for a new batch')
    parser.add_argument('--mean-per-category',type=float,help='Poisson mean of uncaptured items per category for a new batch')
    parser.add_argument('--target-fraction',type=float,default=None,help='Proportional fraction in (0, 1] of items per category for a new batch')
    parser.add_argument('--max-per-category',type=int,default=None,help='Optional per-category cap on sampled items for a new batch')
    parser.add_argument('--overlap-rate',type=float,default=0.0,help='Optional fraction in [0, 1] of batch size to revisit from already-captured items on run 2+')
    parser.add_argument('--detail-max-age-hours',type=float,help='refresh older detail receipts rather than reusing them')
    parser.add_argument('--run-id',help=argparse.SUPPRESS)
    parser.add_argument('--sample-seed',type=int,default=0,help='seed for new per-category batches; persisted selections resume unchanged')
    parser.add_argument('--no-options',action='store_true',help='catalog only; still requires a verified proxy')
    parser.add_argument('--keep-unavailable-menu',action='store_true',
                        help='with --no-options pickup, preserve the visible menu separately when ordering is disabled')
    parser.add_argument('--order-mode',choices=MODES,default='pickup',help='verified order mode (default: pickup)')
    parser.add_argument('--delivery-address',help='full public test address; otherwise choose a nearby public restaurant address')
    parser.add_argument('--item-id',action='append',dest='item_ids',help='restrict new batches to this item ID (repeatable; unfinished batch resumes first)')
    parser.add_argument('--detail-limit',type=int,default=0,help='maximum unique detail items; 0 means all (still captures full catalog)')
    parser.add_argument('--options-delay',nargs=2,type=float,default=OPTIONS_REQUEST_DELAY,metavar=('MIN','MAX'),
                        help='pause range before each item/size request in seconds (default: 4–7)')
    args = parser.parse_args()
    try:
        scrape(args)
    except ProxyVerificationError:
        print("BeyondMenu proxy egress verification failed; capture refused", file=sys.stderr)
        raise SystemExit(2)
    except requests.RequestException:
        # Raw browser/proxy exceptions can contain request or credential data.
        print("BeyondMenu Camoufox REST request failed; capture not written", file=sys.stderr)
        raise SystemExit(2)
    except (CheckpointError,CaptureLockedError,OSError):
        print('BeyondMenu storage/checkpoint unavailable; capture not written',file=sys.stderr)
        raise SystemExit(3)
    except (InteractionError, RuntimeError, ValueError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
