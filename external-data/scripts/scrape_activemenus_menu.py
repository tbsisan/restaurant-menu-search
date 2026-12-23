#!/usr/bin/env python3
"""Capture validated pickup menus from the supported ActiveMenus storefront."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import signal
import uuid

import requests

from activemenus_browser import Browser, prove_context, resource
from activemenus_contract import SCHEMA, SourceError, match_merchant, require_supported, storefront
from activemenus_daypart import (
    assess_activemenus_dayparting,
    compare_activemenus_catalogs,
    daypart_assessment_path,
    daypart_slices_dir,
    merge_activemenus_slices,
    plan_activemenus_shift_probes,
    upsert_activemenus_slice,
)
from activemenus_lifecycle import (
    batch_progress,
    fresh,
    load_activemenus_checkpoint,
    ordinary_inventory,
    plan_detail_pass,
    reusable_across_scopes,
    validate_native_window,
    validate_publication,
)
from camoufox_rest_client import CamoufoxRestClient, ProxyVerificationError
from menu_browser_interactions import InteractionError
from menu_capture_control import Pacing, run_capture
from menu_capture_storage import atomic_json, capture_lock
from menu_daypart_merge import ledger_path, load_active_slice_documents, read_ledger
from menu_observation_history import digest, record_observation
from parse_activemenus_menu import (
    compact_activemenus_document,
    parse_catalog,
    parse_detail,
    parse_restaurant,
    source_body,
)
from scrape_network_policy import require_capture_proxy

PROVIDER = "activemenus"


def now():
    return datetime.now(timezone.utc).isoformat()


def paths(output):
    return Path(f"{output}.checkpoint.json"), Path(f"{output}.attempts.json")


def observe(output, target, catalog, started_at, context, complete, reason, run_id):
    eligible = {key: dict(item) for key, item in catalog["items"].items()
                if item["eligible"]} if catalog else {}
    categories = {key: row["name"] for key, row in catalog["contextual_categories"].items()} if catalog else {}
    return record_observation(
        str(output) + ".discovery-history.json",
        scope={"provider":PROVIDER, "restaurant_id":target.restaurant_id, "source_url":target.url, "order_mode":"pickup"},
        categories=categories,
        items=[{"item_id":key, "category_ids":row["contextual_category_ids"],
                "fields":{k:row[k] for k in ("name", "description", "price_cents", "availability")}}
               for key, row in eligible.items()],
        started_at=started_at, finished_at=now(), timezone=context.get("timezone") if context else None,
        context=context or {"kind":"unverified"}, complete=complete, stop_reason=reason,
        warnings=["opened_for_future_pickup"] if context and context["kind"] == "scheduled" else [],
        diagnostics={"run_id":run_id},
    )


def save_body(output, packet):
    body = packet["body"]
    path = Path(f"{output}.evidence") / f"{digest(body)}.json"
    if not path.exists():
        reference = atomic_json(path, body)
    else:
        data = path.read_bytes()
        if json.loads(data) != body:
            raise SourceError("changed_evidence_body")
        reference = {"path":str(path.resolve()), "sha256":hashlib.sha256(data).hexdigest()}
    return {**{k: v for k, v in packet.items() if k != "body"}, "body_reference":reference}


def describe(error, phase):
    if not error:
        return {"outcome":"success"}
    code = getattr(error, "code", type(error).__name__)
    retryable = False
    if isinstance(error, KeyboardInterrupt):
        kind = "interrupted"
    elif isinstance(error, ProxyVerificationError) or code == "datacenter_proxy_required":
        kind = "proxy_verification_error"
    elif isinstance(error, InteractionError):
        kind = "fulfillment_unverified"
    elif isinstance(error, requests.RequestException):
        status = error.response.status_code if error.response is not None else None
        kind = "browser_capacity_unavailable" if status == 429 else "browser_transport_error"
        if phase.startswith("native_") and status in (409, 504):
            kind = "fulfillment_unverified"
        if phase.endswith("_get") and (status is None or status >= 500):
            retryable = True
    elif isinstance(error, SourceError):
        if code in ("official_backend_required", "official_headed_backend_required"):
            kind = code
        elif code == "profile_in_use":
            kind = "browser_capacity_unavailable"
        elif code == "source_authorization":
            kind, retryable = "source_auth_error", True
        elif code == "source_network_error" or code == "source_http_failure" and (error.status == 429 or error.status >= 500):
            kind, retryable = "source_transport_error", True
        elif code.startswith(("native_", "unsupported_native_")) or "context" in code:
            kind = "fulfillment_unverified"
        elif code.startswith("unsupported") or code.startswith("anonymous_"):
            kind = "unsupported_source"
        elif code == "source_request_limit":
            kind = "capture_limit_reached"
        else:
            kind = "source_data_rejected"
    else:
        kind = "local_worker_error"
    return {"kind":kind, "reason":code, "phase":phase, "outcome":"failure", "retryable":retryable}


def proof_state(state):
    return {k: state[k] for k in ("url", "observed_at", "merchant", "address", "fulfillment", "scheduler")}


def capture(args, *, client_class=CamoufoxRestClient):
    require_supported(args.order_mode, args.pickup_at)
    target = storefront(args.url)
    run_id = args.run_id or uuid.uuid4().hex
    mean = getattr(args, "mean", None)
    target_fraction = getattr(args, "target_fraction", None)
    max_per_section = getattr(args, "max_per_section", None)
    overlap_rate = getattr(args, "overlap_rate", 0.0)
    overlap_rate = 0.0 if overlap_rate is None else overlap_rate
    require_headed = bool(getattr(args, "require_headed", False))
    daypart_mode = getattr(args, "daypart_mode", "auto") or "auto"
    if (not re.fullmatch(r"[a-zA-Z0-9_-]+", run_id)
            or daypart_mode not in ("auto", "all-shifts", "single")
            or type(args.detail_limit) is not int or args.detail_limit < 0
            or type(args.max_source_requests) is not int or args.max_source_requests < 0
            or (args.max_source_requests > 0 and args.max_source_requests < 6 + args.detail_limit)
            or (mean is not None and target_fraction is not None)
            or (mean is not None and (isinstance(mean, bool) or not math.isfinite(mean) or mean <= 0))
            or (target_fraction is not None and (isinstance(target_fraction, bool) or not math.isfinite(target_fraction) or not (0 < target_fraction <= 1.0)))
            or (max_per_section is not None and (type(max_per_section) is not int or max_per_section < 1))
            or (isinstance(overlap_rate, bool) or not math.isfinite(overlap_rate) or not (0.0 <= overlap_rate <= 1.0))):
        raise SourceError("invalid_capture_limits")
    fresh(now(), args.max_age_hours)
    output = Path(args.output)
    checkpoint, attempts = paths(output)
    pacing = Pacing({"request":args.request_delay, "retry":args.retry_delay})
    started_at = now()
    report = {"provider":PROVIDER, "source_url":target.url, "run_id":run_id,
              "status":"running", "started_at":started_at, "stages":[], "requested_pickup_at":args.pickup_at}
    phase = "preflight"
    client = tab = catalog = context = None
    owned = False
    with capture_lock(f"{output}.lock"):
        work = load_activemenus_checkpoint(checkpoint, schema_version=1) or {
            "schema_version":1, "source_url":target.url, "scopes":{},
        }
        if work["source_url"] != target.url:
            raise SourceError("checkpoint_identity_mismatch")
        if "scopes" not in work and isinstance(work.get("entries"), dict):
            # Upgrade the one-item checkpoint format while retaining original evidence.
            work["scopes"] = {}
            for key, receipt in work.pop("entries").items():
                previous = work["scopes"].setdefault(digest(receipt["context"]),
                    {"context":receipt["context"], "last_bookend":receipt["bookend"], "entries":{}, "batches":{}})
                previous["entries"][key] = receipt
        if not isinstance(work.get("scopes"), dict):
            raise SourceError("checkpoint_invalid_scopes")

        def persist():
            atomic_json(checkpoint, compact_activemenus_document(work))
            atomic_json(attempts, report)

        def get(url, kind):
            nonlocal phase
            phase = kind + "_get"
            event = {"phase":phase, "url":url, "attempts":[], "evidence":[]}
            report["stages"].append(event)
            reload = False

            def attempt():
                nonlocal reload
                try:
                    packet = browser.get(url, kind, reload=reload)
                    reference = save_body(output, packet)
                    event["evidence"].append(reference)
                    return (source_body(packet), reference), None
                except (SourceError, requests.RequestException) as error:
                    reload = getattr(error, "code", None) == "source_authorization"
                    return None, error

            def record(_, diagnostics):
                event["attempts"] = diagnostics
                persist()

            result = run_capture(attempt, lambda pair: describe(pair[1], phase), record,
                                 max_attempts=2, pacing=pacing)
            value, error = result.value
            if error:
                raise error
            return value

        def acquire(requested_slot=None):
            state = browser.state()
            requests_by_kind = {k:resource(state, target, k) for k in ("restaurant", "contextual")}
            if not all(requests_by_kind.values()):
                raise SourceError("native_source_routes_missing")
            urls = {k: v["url"] for k, v in requests_by_kind.items()}
            restaurant_data, restaurant_ref = get(urls["restaurant"], "restaurant")
            restaurant = parse_restaurant(restaurant_data, target)
            match_merchant(restaurant, args.expected_name, args.expected_city, args.expected_street)
            context = prove_context(state, target, urls["restaurant"], urls["contextual"],
                                    restaurant, args.timezone, requested_slot)
            ordinary_url = browser.ordinary_url(restaurant["menu_id"])
            observed_ordinary = resource(state, target, "ordinary")
            if observed_ordinary and observed_ordinary["url"] != ordinary_url:
                raise SourceError("menu_identity_mismatch")
            urls["ordinary"] = ordinary_url
            contextual, contextual_ref = get(urls["contextual"], "contextual")
            ordinary, ordinary_ref = get(urls["ordinary"], "ordinary")
            end = browser.state()
            if prove_context(end, target, urls["restaurant"], urls["contextual"], restaurant,
                             args.timezone, requested_slot) != context:
                raise SourceError("fulfillment_context_changed")
            for source in (restaurant_ref, contextual_ref, ordinary_ref):
                validate_native_window(state, end, source)
            return (context, restaurant, parse_catalog(contextual, ordinary, restaurant),
                    {"restaurant":restaurant_ref, "contextual":contextual_ref, "ordinary":ordinary_ref,
                     "before":proof_state(state), "after":proof_state(end)})

        def cleanup():
            nonlocal owned
            if owned and client is not None:
                client.close_session(strict=True)
                if client.current_tab() is not None:
                    raise SourceError("browser_cleanup_unverified")
                owned = False
                report["cleanup_verified"] = True

        persist()
        try:
            if os.environ.get("CAMOUFOX_PROXY_KIND", os.environ.get("CAMOFOX_PROXY_KIND")) not in ("static", "datacenter"):
                raise SourceError("datacenter_proxy_required")
            client = client_class(args.server, args.user, geo_mode="session-location")
            require_capture_proxy(client.proxy, "ActiveMenus capture")
            if client_class is CamoufoxRestClient:
                health_response = requests.get(f"{args.server.rstrip('/')}/health", timeout=10)
                health_response.raise_for_status()
                health = health_response.json()
            else:
                health = getattr(client, "health_info", None)
                if health is None:
                    health_response = requests.get(f"{args.server.rstrip('/')}/health", timeout=10)
                    health_response.raise_for_status()
                    health = health_response.json()
            if health.get("backend") != "official-camoufox" or type(health.get("headless")) is not bool:
                raise SourceError("official_backend_required")
            if require_headed and health.get("headless") is not False:
                raise SourceError("official_headed_backend_required")
            if client.current_tab() is not None:
                raise SourceError("profile_in_use")
            owned = True
            phase = "browser_open"
            tab = client.open_tab(target.url, args.lat, args.lon, args.timezone)
            if not client.route_verified:
                raise ProxyVerificationError("Browser egress unverified")
            initial_budget = args.max_source_requests if args.max_source_requests > 0 else 12
            browser = Browser(client, tab, target, pacing, initial_budget)
            phase = "native_prepare"
            browser.prepare(args.pickup_at, args.timezone)
            context, restaurant, catalog, initial = acquire(args.pickup_at)
            observe(output, target, catalog, initial["before"]["observed_at"], context, True, "initial_inventory", run_id)
            phase = "detail_selection"
            scope_id = digest(context)
            work["active_scope"] = scope_id
            scope = work["scopes"].setdefault(scope_id, {"context":context, "entries":{}, "batches":{}})
            scope["last_bookend"] = initial
            if scope["context"] != context:
                raise SourceError("checkpoint_context_mismatch")
            successes, rejected = reusable_across_scopes(
                work, target, context, catalog, args.pickup_at, args.max_age_hours
            )
            for k, r in successes.items():
                if k not in scope["entries"]:
                    scope["entries"][k] = r
            report["reuse_rejections"] = rejected
            candidates = {key for key, item in catalog["items"].items() if item["eligible"]}
            explicit = list(dict.fromkeys(args.item_key or ()))
            batch_id = digest(explicit)
            previous = scope["batches"].get(batch_id, {})
            failure_counts = scope.setdefault("failure_counts", {})
            plan = plan_detail_pass(
                catalog,
                candidates,
                successes,
                previous,
                explicit=explicit,
                mean=mean,
                target_fraction=target_fraction,
                max_per_section=max_per_section,
                overlap_rate=overlap_rate,
                detail_limit=args.detail_limit,
                failure_counts=failure_counts,
                seed=run_id,
            )
            selection = plan["selection"]
            pending = plan["pending_keys"]
            revisit_keys = plan["revisit_keys"]
            visit_order = plan["visit_order"]
            if not selection["selected_keys"] and candidates and candidates <= set(successes):
                selection = {
                    "selected_keys": sorted(candidates),
                    "deferred_keys": [],
                    "pending_keys": [],
                    "resumed": False,
                }
            if args.max_source_requests == 0:
                browser.remaining = max(browser.remaining, 6 + 2 * len(visit_order) + 6)
            elif revisit_keys:
                # Never let optional overlap revisits starve pending items or the final bookend.
                revisit_budget = max(0, browser.remaining - 3 - len(pending))
                if len(revisit_keys) > revisit_budget:
                    revisit_keys = revisit_keys[:revisit_budget]
                    pending_set = set(pending)
                    allowed_revisit = set(revisit_keys)
                    visit_order = [k for k in visit_order if k in pending_set or k in allowed_revisit]
            revisit_set = set(revisit_keys)
            scope["batches"][batch_id] = {k: selection[k] for k in ("selected_keys", "deferred_keys")}
            failed = {}
            revisit_failures = {}
            new_successes = []
            revisited_keys = []
            report["batch"] = batch_progress(selection, candidates, successes)
            if revisit_keys:
                report["planned_revisit_keys"] = revisit_keys
            persist()
            for key in visit_order:
                item = catalog["items"][key]
                is_revisit = key in revisit_set
                before = browser.state()
                detail, source = get(browser.detail_url(item["id"], initial["contextual"]["url"]), "detail")
                after = browser.state()
                phase = "detail_validation"
                validate_native_window(before, after, source)
                for state in (before, after):
                    if prove_context(state, target, initial["restaurant"]["url"], initial["contextual"]["url"],
                                     restaurant, args.timezone, args.pickup_at) != context:
                        raise SourceError("detail_fulfillment_context_changed")
                normalized = parse_detail(detail, item, restaurant)
                if normalized["unresolved_rules"]:
                    if is_revisit:
                        revisit_failures[key] = {"kind":"unresolved_detail_rules", "source":source, "value":normalized}
                    else:
                        failed[key] = {"kind":"unresolved_detail_rules", "source":source, "value":normalized}
                        failure_counts[key] = failure_counts.get(key, 0) + 1
                else:
                    receipt = {"key":key, "context":context, "item":item, "source":source, "bookend":initial,
                               "value":normalized, "before":proof_state(before), "after":proof_state(after),
                               "egress":client.egress_evidence}
                    scope["entries"][key] = successes[key] = receipt
                    if is_revisit:
                        revisited_keys.append(key)
                    else:
                        new_successes.append(key)
                        failure_counts.pop(key, None)
                report["batch"] = batch_progress(selection, candidates, successes, failed)
                report["new_successful_keys"] = new_successes
                if revisited_keys:
                    report["revisited_keys"] = revisited_keys
                if revisit_failures:
                    report["revisit_failures"] = revisit_failures
                persist()
            end_context, end_restaurant, end_catalog, final = acquire(args.pickup_at)
            phase = "catalog_bookend_validation"
            if end_context != context or end_restaurant != restaurant or ordinary_inventory(end_catalog) != ordinary_inventory(catalog):
                raise SourceError("catalog_bookend_context_or_inventory_changed")
            observe(output, target, end_catalog, final["before"]["observed_at"], context, True, "final_inventory", run_id)
            scope["last_bookend"] = final
            batch = batch_progress(selection, candidates, successes, failed)
            menu_complete = bool(candidates) and candidates == set(successes)
            primary_publication = {
                "schema":SCHEMA, "provider":PROVIDER, "run_id":run_id, "source_url":target.url,
                "requested_pickup_at":args.pickup_at, "context":context, "restaurant":restaurant,
                "catalog":end_catalog, "initial":initial, "final":final, "details":successes,
                "batch":batch, "failures":failed, "new_successful_keys":new_successes,
                "batch_complete":batch["complete"], "menu_complete":menu_complete, "restaurant_complete":False,
                "runtime_verified":True, "egress":client.egress_evidence,
            }
            if revisited_keys:
                primary_publication["revisited_keys"] = revisited_keys
            validate_publication(
                compact_activemenus_document(primary_publication),
                target,
                requested=args.pickup_at,
                age=args.max_age_hours,
            )

            # Daypart shift discovery & multi-shift capture in the same verified browser tab
            phase = "daypart_shift_probe"
            daypart_scope = {"provider":PROVIDER, "restaurant_id":target.restaurant_id, "order_mode":"pickup"}
            existing_ledger = None
            try:
                existing_ledger = read_ledger(ledger_path(output), scope=daypart_scope)
            except Exception:
                existing_ledger = None
            cached_probe_state = (existing_ledger or {}).get("probe_state") or None
            shift_plan = plan_activemenus_shift_probes(
                declared_hours=restaurant.get("declared_hours"),
                primary_context=context,
                primary_catalog=end_catalog,
                reference_now=datetime.now(timezone.utc),
                cached_probe_state=cached_probe_state,
                daypart_mode=daypart_mode,
                explicit_pickup_at=args.pickup_at,
                explicit_item_keys=explicit,
            )
            primary_shift = shift_plan["primary_shift"]
            probed_shifts = [{
                "shift_name": primary_shift["shift_name"],
                "slug": primary_shift["slug"],
                "shift_code": context["shift"],
                "slice_id": f"shift:{primary_shift['slug']}",
                "service_date": context["service_date"],
                "pickup_at": context.get("pickup_at"),
                "menu_id": restaurant["menu_id"],
                "eligible_count": len(candidates),
                "diverged": False,
                "status": "primary",
            }]
            if shift_plan["action"] == "fresh_probe_cached" and isinstance(cached_probe_state, dict):
                for prev_shift in cached_probe_state.get("probed_shifts") or ():
                    if isinstance(prev_shift, dict) and prev_shift.get("slug") != primary_shift["slug"]:
                        probed_shifts.append(dict(prev_shift))

            divergent_slices = []
            shifts_diverged = bool((cached_probe_state or {}).get("shifts_diverged")) if shift_plan["action"] == "fresh_probe_cached" else False
            probe_complete = not bool(shift_plan.get("deferred_horizon"))
            total_new_details = len(new_successes)

            if shift_plan["action"] == "probe_shifts":
                for shift_target in shift_plan["targets"]:
                    if args.max_source_requests == 0:
                        browser.remaining = max(browser.remaining, 12)
                    elif browser.remaining < 6:
                        probed_shifts.append({
                            "shift_name": shift_target["shift_name"],
                            "slug": shift_target["slug"],
                            "slice_id": shift_target["slice_id"],
                            "service_date": shift_target["service_date"],
                            "status": "request_budget_exhausted",
                            "diverged": False,
                        })
                        probe_complete = False
                        break
                    try:
                        _, chosen_slot_iso, miss_reason = browser.prepare_window(
                            service_date=shift_target["service_date"],
                            window_start_min=shift_target["window_start_min"],
                            window_end_min=shift_target["window_end_min"],
                            preferred_min=shift_target["preferred_min"],
                            timezone=args.timezone,
                        )
                    except (SourceError, InteractionError, requests.RequestException) as probe_err:
                        browser.close_scheduler()
                        probed_shifts.append({
                            "shift_name": shift_target["shift_name"],
                            "slug": shift_target["slug"],
                            "slice_id": shift_target["slice_id"],
                            "service_date": shift_target["service_date"],
                            "status": f"probe_error:{getattr(probe_err, 'code', type(probe_err).__name__)}",
                            "diverged": False,
                        })
                        probe_complete = False
                        break
                    if chosen_slot_iso is None:
                        probed_shifts.append({
                            "shift_name": shift_target["shift_name"],
                            "slug": shift_target["slug"],
                            "slice_id": shift_target["slice_id"],
                            "service_date": shift_target["service_date"],
                            "status": miss_reason or "slot_unavailable",
                            "diverged": False,
                        })
                        probe_complete = False
                        continue
                    try:
                        s_context, s_restaurant, s_catalog, s_initial = acquire(chosen_slot_iso)
                    except (SourceError, InteractionError, requests.RequestException) as probe_err:
                        probed_shifts.append({
                            "shift_name": shift_target["shift_name"],
                            "slug": shift_target["slug"],
                            "slice_id": shift_target["slice_id"],
                            "service_date": shift_target["service_date"],
                            "pickup_at": chosen_slot_iso,
                            "status": f"acquire_error:{getattr(probe_err, 'code', type(probe_err).__name__)}",
                            "diverged": False,
                        })
                        probe_complete = False
                        break

                    diff = compare_activemenus_catalogs(restaurant, end_catalog, s_restaurant, s_catalog)
                    if not diff["diverged"]:
                        probed_shifts.append({
                            "shift_name": shift_target["shift_name"],
                            "slug": shift_target["slug"],
                            "shift_code": s_context["shift"],
                            "slice_id": shift_target["slice_id"],
                            "service_date": s_context["service_date"],
                            "pickup_at": chosen_slot_iso,
                            "menu_id": s_restaurant["menu_id"],
                            "eligible_count": diff["candidate_eligible_count"],
                            "diverged": False,
                            "status": "uniform_with_primary",
                        })
                        continue

                    # Divergent shift catalog discovered -> reuse checkpointed shared items, fetch ONLY new/changed items!
                    shifts_diverged = True
                    observe(output, target, s_catalog, s_initial["before"]["observed_at"], s_context, True,
                            f"shift_initial:{shift_target['slug']}", run_id)
                    s_scope_id = digest(s_context)
                    s_scope = work["scopes"].setdefault(s_scope_id, {"context":s_context, "entries":{}, "batches":{}})
                    s_scope["last_bookend"] = s_initial
                    s_successes, _ = reusable_across_scopes(
                        work, target, s_context, s_catalog, chosen_slot_iso, args.max_age_hours
                    )
                    for k, r in s_successes.items():
                        if k not in s_scope["entries"]:
                            s_scope["entries"][k] = r
                    reused_count = len(s_successes)
                    s_candidates = {k for k, it in s_catalog["items"].items() if it["eligible"]}
                    exclusive_keys = (set(diff["new_eligible_keys"]) | set(diff["price_or_name_diff_keys"])) & s_candidates
                    # During partial proportional passes focus secondary shift on shift-exclusive/price-changed items;
                    # once primary is complete (or unfractioned full pass) cover all remaining eligible shift items.
                    use_exclusive = bool(
                        not menu_complete
                        and (target_fraction is not None or mean is not None)
                        and (exclusive_keys - s_successes.keys())
                    )
                    s_pool = exclusive_keys if use_exclusive else s_candidates
                    s_batch_id = digest([shift_target["slice_id"], "exclusive" if use_exclusive else "full", explicit])
                    s_prev = s_scope["batches"].get(s_batch_id, {})
                    s_failure_counts = s_scope.setdefault("failure_counts", {})
                    if args.detail_limit > 0:
                        rem_limit = max(0, args.detail_limit - total_new_details)
                    else:
                        rem_limit = 0
                    if args.detail_limit > 0 and rem_limit == 0:
                        s_selection = {
                            "selected_keys": sorted(s_candidates & s_successes.keys()),
                            "deferred_keys": [],
                            "pending_keys": [],
                            "resumed": False,
                        }
                        s_pending = []
                    else:
                        s_plan = plan_detail_pass(
                            s_catalog,
                            s_pool,
                            s_successes,
                            s_prev,
                            mean=mean,
                            target_fraction=target_fraction,
                            max_per_section=max_per_section,
                            overlap_rate=0.0,
                            detail_limit=rem_limit,
                            failure_counts=s_failure_counts,
                            seed=f"{run_id}:{shift_target['slug']}",
                        )
                        s_selection = s_plan["selection"]
                        s_pending = s_plan["pending_keys"]
                    if not s_selection["selected_keys"] and s_candidates and s_candidates <= set(s_successes):
                        s_selection = {
                            "selected_keys": sorted(s_candidates),
                            "deferred_keys": [],
                            "pending_keys": [],
                            "resumed": False,
                        }
                    if args.max_source_requests == 0:
                        browser.remaining = max(browser.remaining, 6 + 2 * len(s_pending) + 6)
                    else:
                        allowed = max(0, browser.remaining - 3)
                        if len(s_pending) > allowed:
                            s_pending = s_pending[:allowed]
                    s_scope["batches"][s_batch_id] = {k: s_selection[k] for k in ("selected_keys", "deferred_keys")}
                    s_failed = {}
                    s_new_successes = []
                    persist()
                    for key in s_pending:
                        item = s_catalog["items"][key]
                        before = browser.state()
                        detail, source = get(browser.detail_url(item["id"], s_initial["contextual"]["url"]), "detail")
                        after = browser.state()
                        phase = "detail_validation"
                        validate_native_window(before, after, source)
                        for st in (before, after):
                            if prove_context(st, target, s_initial["restaurant"]["url"], s_initial["contextual"]["url"],
                                             s_restaurant, args.timezone, chosen_slot_iso) != s_context:
                                raise SourceError("detail_fulfillment_context_changed")
                        normalized = parse_detail(detail, item, s_restaurant)
                        if normalized["unresolved_rules"]:
                            s_failed[key] = {"kind":"unresolved_detail_rules", "source":source, "value":normalized}
                            s_failure_counts[key] = s_failure_counts.get(key, 0) + 1
                        else:
                            receipt = {"key":key, "context":s_context, "item":item, "source":source, "bookend":s_initial,
                                       "value":normalized, "before":proof_state(before), "after":proof_state(after),
                                       "egress":client.egress_evidence}
                            s_scope["entries"][key] = s_successes[key] = receipt
                            s_new_successes.append(key)
                            total_new_details += 1
                            s_failure_counts.pop(key, None)
                        persist()
                    s_end_context, s_end_restaurant, s_end_catalog, s_final = acquire(chosen_slot_iso)
                    if (s_end_context != s_context or s_end_restaurant != s_restaurant
                            or ordinary_inventory(s_end_catalog) != ordinary_inventory(s_catalog)):
                        raise SourceError("catalog_bookend_context_or_inventory_changed")
                    observe(output, target, s_end_catalog, s_final["before"]["observed_at"], s_context, True,
                            f"shift_final:{shift_target['slug']}", run_id)
                    s_scope["last_bookend"] = s_final
                    s_batch = batch_progress(s_selection, s_candidates, s_successes, s_failed)
                    s_menu_complete = bool(s_candidates) and s_candidates == set(s_successes)
                    shift_pub = {
                        "schema":SCHEMA, "provider":PROVIDER, "run_id":run_id, "source_url":target.url,
                        "requested_pickup_at":chosen_slot_iso, "context":s_context, "restaurant":s_restaurant,
                        "catalog":s_end_catalog, "initial":s_initial, "final":s_final, "details":s_successes,
                        "batch":s_batch, "failures":s_failed, "new_successful_keys":s_new_successes,
                        "batch_complete":s_batch["complete"], "menu_complete":s_menu_complete, "restaurant_complete":False,
                        "runtime_verified":True, "egress":client.egress_evidence,
                    }
                    validate_publication(
                        compact_activemenus_document(shift_pub),
                        target,
                        requested=chosen_slot_iso,
                        age=args.max_age_hours,
                    )
                    s_kind = "menu" if diff["menu_id_changed"] else "window"
                    s_label = f"{shift_target['shift_name']} (shift {s_context['shift']})"
                    divergent_slices.append({
                        "slice_id": shift_target["slice_id"],
                        "kind": s_kind,
                        "label": s_label,
                        "document": shift_pub,
                        "observed_at": s_final["after"]["observed_at"],
                        "complete": s_menu_complete,
                        "scheduled_for": {"service_date": s_context["service_date"], "pickup_at": chosen_slot_iso, "shift": s_context["shift"]},
                        "menu_ids": [s_restaurant["menu_id"]],
                    })
                    probed_shifts.append({
                        "shift_name": shift_target["shift_name"],
                        "slug": shift_target["slug"],
                        "shift_code": s_context["shift"],
                        "slice_id": shift_target["slice_id"],
                        "service_date": s_context["service_date"],
                        "pickup_at": chosen_slot_iso,
                        "menu_id": s_restaurant["menu_id"],
                        "eligible_count": len(s_candidates),
                        "reused_details": reused_count,
                        "fetched_details": len(s_new_successes),
                        "diverged": True,
                        "status": "captured",
                        "diff": {
                            "menu_id_changed": diff["menu_id_changed"],
                            "new_eligible_count": len(diff["new_eligible_keys"]),
                            "missing_eligible_count": len(diff["missing_eligible_keys"]),
                            "price_or_name_diff_count": len(diff["price_or_name_diff_keys"]),
                        },
                    })

            cleanup()

            # Compute DaypartAssessment and persist ledger + merged publication
            history_path = Path(str(output) + ".discovery-history.json")
            history_doc = None
            if history_path.exists():
                try:
                    history_doc = json.loads(history_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    history_doc = None
            assessed_at = now()
            assessment = assess_activemenus_dayparting(
                restaurant=restaurant,
                catalog=end_catalog,
                probed_shifts=probed_shifts,
                history=history_doc,
                observed_at=assessed_at,
            )
            assessment_dict = assessment.to_dict()
            atomic_json(daypart_assessment_path(output), assessment_dict)

            probed_ok_slugs = sorted({
                p["slug"] for p in probed_shifts
                if p.get("slug") and p.get("status") in ("primary", "uniform_with_primary", "captured")
            })
            probe_state = {
                "last_probed_at": assessed_at if shift_plan["action"] == "probe_shifts" else (
                    (cached_probe_state or {}).get("last_probed_at") or assessed_at
                ),
                "daypart_mode": daypart_mode,
                "action": shift_plan["action"],
                "reason": shift_plan["reason"],
                "declared_open_shifts": shift_plan["declared_open_shifts"],
                "probed_shift_slugs": probed_ok_slugs,
                "probed_shifts": probed_shifts,
                "deferred_horizon": shift_plan.get("deferred_horizon") or [],
                "shifts_diverged": shifts_diverged,
                "has_dayparting": assessment.verdict == "confirmed_dayparting",
                "probe_complete": probe_complete,
            }
            all_declared_uniform = (
                not shifts_diverged
                and probe_complete
                and bool(shift_plan["declared_open_shifts"])
                and len(probed_ok_slugs) >= len(shift_plan["declared_open_shifts"])
                and not shift_plan["catalog_signals"]["out_of_shift_ordinary_keys"]
                and not shift_plan["catalog_signals"]["restricted_availability_items"]
                and not shift_plan["catalog_signals"]["restricted_day_items"]
            )
            if all_declared_uniform:
                primary_slice_id = f"menu:{restaurant['menu_id']}:all_shifts"
                primary_slice_kind = "full_catalog"
                primary_slice_label = f"All Shifts ({', '.join(shift_plan['declared_open_shifts'])})"
            else:
                primary_slice_id = f"shift:{primary_shift['slug']}"
                primary_slice_kind = "live" if context["kind"] == "asap" else "window"
                primary_slice_label = f"{primary_shift['shift_name']} (shift {context['shift']})"

            sdir = daypart_slices_dir(output)
            ledger = upsert_activemenus_slice(
                output,
                scope=daypart_scope,
                slice_id=primary_slice_id,
                kind=primary_slice_kind,
                label=primary_slice_label,
                document=primary_publication,
                observed_at=final["after"]["observed_at"],
                complete=menu_complete,
                slices_dir=sdir,
                scheduled_for=(
                    {"service_date": context["service_date"], "pickup_at": context["pickup_at"], "shift": context["shift"]}
                    if context["kind"] == "scheduled" else None
                ),
                menu_ids=[restaurant["menu_id"]],
                probe_state=probe_state,
            )
            for s_entry in divergent_slices:
                ledger = upsert_activemenus_slice(
                    output,
                    scope=daypart_scope,
                    slice_id=s_entry["slice_id"],
                    kind=s_entry["kind"],
                    label=s_entry["label"],
                    document=s_entry["document"],
                    observed_at=s_entry["observed_at"],
                    complete=s_entry["complete"],
                    slices_dir=sdir,
                    scheduled_for=s_entry["scheduled_for"],
                    menu_ids=s_entry["menu_ids"],
                    probe_state=probe_state,
                )

            active_slices = load_active_slice_documents(ledger)
            compacted_publication = merge_activemenus_slices(
                active_slices,
                primary_slice_id=primary_slice_id,
                run_id=run_id,
                requested_pickup_at=args.pickup_at,
                daypart_assessment=assessment_dict,
                daypart_probe=probe_state,
            )
            validated_details = validate_publication(
                compacted_publication, target, requested=args.pickup_at, age=args.max_age_hours
            )
            publication_ref = atomic_json(output, compacted_publication)
            report["publication"] = publication_ref
            report["daypart_assessment"] = assessment_dict
            report["daypart_probe"] = probe_state
            final_complete = bool(compacted_publication["menu_complete"])
            final_eligible = sum(
                1 for it in compacted_publication["catalog"]["items"].values()
                if isinstance(it, dict) and it.get("eligible")
            )
            status = "complete" if final_complete else "partial"
            report.update(
                status=status,
                finished_at=now(),
                captured=len(validated_details),
                eligible=final_eligible,
                unresolved=len(compacted_publication.get("failures") or {}),
                new_successful_keys=compacted_publication.get("new_successful_keys") or [],
            )
            persist()
            print(json.dumps({
                "status":status,
                "captured":len(validated_details),
                "new":len(compacted_publication.get("new_successful_keys") or []),
                "revisited":len(compacted_publication.get("revisited_keys") or []),
                "eligible":final_eligible,
                "batch_complete":bool(compacted_publication["batch_complete"]),
                "daypart_verdict":assessment.verdict,
                "daypart_slices":compacted_publication["daypart_coverage"]["slice_count"],
                "context":context,
            }))
            return 0
        except (Exception, KeyboardInterrupt) as error:
            report.update(status="failed", finished_at=now(), failure=describe(error, phase))
            try:
                cleanup()
            except (SourceError, requests.RequestException):
                report["cleanup_verified"] = False
            observe(output, target, catalog, started_at, context, False, report["failure"]["reason"], run_id)
            persist()
            print(json.dumps(report["failure"]))
            return 130 if isinstance(error, KeyboardInterrupt) else 1


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("url")
    cli.add_argument("--output", type=Path, required=True)
    cli.add_argument("--user", required=True)
    cli.add_argument("--server", default="http://localhost:9377")
    cli.add_argument("--run-id")
    cli.add_argument("--order-mode", default="pickup")
    cli.add_argument("--pickup-at", help="asap or exact ISO 8601 local slot with offset")
    cli.add_argument("--timezone", default="America/Detroit")
    cli.add_argument("--lat", default=42.197513, type=float)
    cli.add_argument("--lon", default=-83.269677, type=float)
    cli.add_argument("--item-key", action="append")
    cli.add_argument("--detail-limit", type=int, default=0,
                     help="maximum new detail items per run (0 means full sampled batch)")
    cli.add_argument("--mean", "--mean-per-section", dest="mean", type=float, default=None)
    cli.add_argument("--target-fraction", type=float, default=None,
                     help="proportional menu fraction per run in (0, 1]; absorbs <=5 tail items")
    cli.add_argument("--max-per-section", type=int, default=None,
                     help="optional per-section item cap per run")
    cli.add_argument("--overlap-rate", type=float, default=0.0,
                     help="fraction in [0, 1] of batch size to revisit from already-captured items on run 2+")
    cli.add_argument("--require-headed", action="store_true",
                     help="require a headed official Camoufox REST backend instead of accepting headless")
    cli.add_argument("--daypart-mode", choices=("auto", "all-shifts", "single"), default="auto",
                     help="shift/daypart capture strategy: auto (probe open declared shifts when unpinned), all-shifts (force probe), or single")
    cli.add_argument("--expected-name")
    cli.add_argument("--expected-city")
    cli.add_argument("--expected-street")
    cli.add_argument("--max-age-hours", type=float, default=24)
    cli.add_argument("--max-source-requests", type=int, default=0,
                     help="maximum source API requests per run (0 auto-sizes for the scheduled batch)")
    cli.add_argument("--request-delay", type=float, default=.35)
    cli.add_argument("--retry-delay", type=float, default=1)
    return cli


def main():
    def interrupt(*_):
        raise KeyboardInterrupt()
    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(capture(parser().parse_args()))


if __name__ == "__main__":
    main()
