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
from activemenus_lifecycle import (
    batch_progress, fresh, ordinary_inventory, reusable, select_batch, validate_native_window, validate_publication,
)
from camoufox_rest_client import CamoufoxRestClient, ProxyVerificationError
from menu_browser_interactions import InteractionError
from menu_capture_control import Pacing, run_capture
from menu_capture_storage import atomic_json, capture_lock, load_checkpoint
from menu_detail_queue import sample_categories
from menu_observation_history import digest, record_observation
from parse_activemenus_menu import parse_catalog, parse_detail, parse_restaurant, source_body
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
        if code == "source_authorization":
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


def capture(args):
    require_supported(args.order_mode, args.pickup_at)
    target = storefront(args.url)
    run_id = args.run_id or uuid.uuid4().hex
    if (not re.fullmatch(r"[a-zA-Z0-9_-]+", run_id) or args.detail_limit < 1
            or args.max_source_requests < 6 + args.detail_limit
            or args.mean is not None and (not math.isfinite(args.mean) or args.mean <= 0)):
        raise SourceError("invalid_capture_limits")
    fresh(now(), args.max_age_hours)
    output = Path(args.output)
    checkpoint, attempts = paths(output)
    client = CamoufoxRestClient(args.server, args.user, geo_mode="explicit-wins")
    pacing = Pacing({"request":args.request_delay, "retry":args.retry_delay})
    started_at = now()
    report = {"provider":PROVIDER, "source_url":target.url, "run_id":run_id,
              "status":"running", "started_at":started_at, "stages":[], "requested_pickup_at":args.pickup_at}
    phase = "preflight"
    tab = catalog = context = None
    owned = False
    with capture_lock(f"{output}.lock"):
        work = load_checkpoint(checkpoint, schema_version=1) or {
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
            atomic_json(checkpoint, work)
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

        def acquire():
            state = browser.state()
            requests_by_kind = {k:resource(state, target, k) for k in ("restaurant", "contextual")}
            if not all(requests_by_kind.values()):
                raise SourceError("native_source_routes_missing")
            urls = {k: v["url"] for k, v in requests_by_kind.items()}
            restaurant_data, restaurant_ref = get(urls["restaurant"], "restaurant")
            restaurant = parse_restaurant(restaurant_data, target)
            match_merchant(restaurant, args.expected_name, args.expected_city, args.expected_street)
            context = prove_context(state, target, urls["restaurant"], urls["contextual"],
                                    restaurant, args.timezone, args.pickup_at)
            ordinary_url = browser.ordinary_url(restaurant["menu_id"])
            observed_ordinary = resource(state, target, "ordinary")
            if observed_ordinary and observed_ordinary["url"] != ordinary_url:
                raise SourceError("menu_identity_mismatch")
            urls["ordinary"] = ordinary_url
            contextual, contextual_ref = get(urls["contextual"], "contextual")
            ordinary, ordinary_ref = get(urls["ordinary"], "ordinary")
            end = browser.state()
            if prove_context(end, target, urls["restaurant"], urls["contextual"], restaurant,
                             args.timezone, args.pickup_at) != context:
                raise SourceError("fulfillment_context_changed")
            for source in (restaurant_ref, contextual_ref, ordinary_ref):
                validate_native_window(state, end, source)
            return (context, restaurant, parse_catalog(contextual, ordinary, restaurant),
                    {"restaurant":restaurant_ref, "contextual":contextual_ref, "ordinary":ordinary_ref,
                     "before":proof_state(state), "after":proof_state(end)})

        def cleanup():
            nonlocal owned
            if owned:
                client.close_session(strict=True)
                if client.current_tab() is not None:
                    raise SourceError("browser_cleanup_unverified")
                owned = False
                report["cleanup_verified"] = True

        persist()
        try:
            if os.environ.get("CAMOUFOX_PROXY_KIND", os.environ.get("CAMOFOX_PROXY_KIND")) not in ("static", "datacenter"):
                raise SourceError("datacenter_proxy_required")
            require_capture_proxy(client.proxy, "ActiveMenus capture")
            health_response = requests.get(f"{args.server.rstrip('/')}/health", timeout=10)
            health_response.raise_for_status()
            health = health_response.json()
            if health.get("backend") != "official-camoufox" or health.get("headless") is not False:
                raise SourceError("official_headed_backend_required")
            if client.current_tab() is not None:
                raise SourceError("profile_in_use")
            owned = True
            phase = "browser_open"
            tab = client.open_tab(target.url, args.lat, args.lon, args.timezone)
            if not client.route_verified:
                raise ProxyVerificationError("Browser egress unverified")
            browser = Browser(client, tab, target, pacing, args.max_source_requests)
            phase = "native_prepare"
            browser.prepare(args.pickup_at, args.timezone)
            context, restaurant, catalog, initial = acquire()
            observe(output, target, catalog, initial["before"]["observed_at"], context, True, "initial_inventory", run_id)
            phase = "detail_selection"
            scope_id = digest(context)
            work["active_scope"] = scope_id
            scope = work["scopes"].setdefault(scope_id, {"context":context, "entries":{}, "batches":{}})
            scope["last_bookend"] = initial
            if scope["context"] != context:
                raise SourceError("checkpoint_context_mismatch")
            successes, rejected = reusable(scope, target, catalog, args.pickup_at, args.max_age_hours)
            report["reuse_rejections"] = rejected
            candidates = {key for key, item in catalog["items"].items() if item["eligible"]}
            explicit = list(dict.fromkeys(args.item_key or ()))
            batch_id = digest(explicit)
            previous = scope["batches"].get(batch_id, {})
            if not previous and set(explicit) - candidates:
                raise SourceError("selected_item_unavailable")
            categories = {cid: [key for key in cat["items"] if key in candidates]
                          for cid, cat in catalog["contextual_categories"].items()}

            def sample():
                if explicit:
                    return [key for key in explicit if key in candidates]
                policy = {"count":1} if args.mean is None else {"mean":args.mean}
                return sample_categories(categories, successes, rng=random.Random(run_id), **policy)[0]

            selection = select_batch(candidates, successes, previous, sample)
            scope["batches"][batch_id] = {k: selection[k] for k in ("selected_keys", "deferred_keys")}
            failed = {}
            new_successes = []
            failure_counts = scope.setdefault("failure_counts", {})
            report["batch"] = batch_progress(selection, candidates, successes)
            persist()
            for key in sorted(selection["pending_keys"], key=lambda key: failure_counts.get(key, 0))[:args.detail_limit]:
                item = catalog["items"][key]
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
                    failed[key] = {"kind":"unresolved_detail_rules", "source":source, "value":normalized}
                    failure_counts[key] = failure_counts.get(key, 0) + 1
                else:
                    receipt = {"key":key, "context":context, "item":item, "source":source, "bookend":initial,
                               "value":normalized, "before":proof_state(before), "after":proof_state(after),
                               "egress":client.egress_evidence}
                    scope["entries"][key] = successes[key] = receipt
                    new_successes.append(key)
                    failure_counts.pop(key, None)
                report["batch"] = batch_progress(selection, candidates, successes, failed)
                report["new_successful_keys"] = new_successes
                persist()
            end_context, end_restaurant, end_catalog, final = acquire()
            phase = "catalog_bookend_validation"
            if end_context != context or end_restaurant != restaurant or ordinary_inventory(end_catalog) != ordinary_inventory(catalog):
                raise SourceError("catalog_bookend_context_or_inventory_changed")
            observe(output, target, end_catalog, final["before"]["observed_at"], context, True, "final_inventory", run_id)
            scope["last_bookend"] = final
            batch = batch_progress(selection, candidates, successes, failed)
            menu_complete = bool(candidates) and candidates == set(successes)
            cleanup()
            publication = {"schema":SCHEMA, "provider":PROVIDER, "run_id":run_id, "source_url":target.url,
                           "requested_pickup_at":args.pickup_at, "context":context, "restaurant":restaurant,
                           "catalog":end_catalog, "initial":initial, "final":final, "details":successes,
                           "batch":batch, "failures":failed, "new_successful_keys":new_successes,
                           "batch_complete":batch["complete"], "menu_complete":menu_complete, "restaurant_complete":False,
                           "runtime_verified":True, "egress":client.egress_evidence}
            validate_publication(publication, target, requested=args.pickup_at, age=args.max_age_hours)
            publication_ref = atomic_json(output, publication)
            report["publication"] = publication_ref
            status = "complete" if menu_complete else "partial"
            report.update(status=status, finished_at=now(), captured=len(successes), eligible=len(candidates),
                          unresolved=len(failed))
            persist()
            print(json.dumps({"status":status, "captured":len(successes), "new":len(new_successes),
                              "eligible":len(candidates), "batch_complete":batch["complete"], "context":context}))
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
    cli.add_argument("--detail-limit", type=int, default=1)
    cli.add_argument("--mean", type=float)
    cli.add_argument("--expected-name")
    cli.add_argument("--expected-city")
    cli.add_argument("--expected-street")
    cli.add_argument("--max-age-hours", type=float, default=24)
    cli.add_argument("--max-source-requests", type=int, default=10)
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
