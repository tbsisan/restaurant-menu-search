#!/usr/bin/env python3
"""Bounded native e|tab pickup inventory and detail capture."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import random
import re
import signal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import uuid

import requests

from camoufox_rest_client import CamoufoxRestClient, ProxyVerificationError
from menu_capture_control import Pacing, run_capture
from menu_capture_storage import atomic_json, capture_lock, load_checkpoint
from menu_detail_queue import capture_progress, sample_categories
from menu_observation_history import digest, record_observation
from priority_commerce_browser import Browser
from priority_commerce_contract import PriorityCommerceError, require_supported, storefront
from priority_commerce_data import cents, parse_catalog, parse_detail, parse_venue
from priority_commerce_lifecycle import detail_record, fresh, reusable, select, validate_publication
from scrape_network_policy import require_capture_proxy


PROVIDER = "priority-commerce"


def now():
    return datetime.now(timezone.utc).isoformat()


def paths(output):
    output = Path(output)
    return Path(str(output) + ".checkpoint.json"), Path(str(output) + ".attempts.json")


def classify(error, phase):
    code = getattr(error, "code", type(error).__name__)
    kind, retryable = "local_worker_error", False
    if isinstance(error, KeyboardInterrupt):
        kind = "interrupted"
    elif isinstance(error, ProxyVerificationError):
        kind = "proxy_verification_error"
    elif isinstance(error, requests.RequestException):
        status = error.response.status_code if error.response is not None else None
        kind = "browser_capacity_unavailable" if status == 429 else "browser_transport_error"
        if phase.startswith("native_") or status == 409:
            kind = "interaction_unverified"
        retryable = phase.endswith("_get") and (status is None or status >= 500)
    elif isinstance(error, PriorityCommerceError):
        status = error.status
        if code == "source_network_error" or status and (status == 429 or status >= 500):
            kind, retryable = "source_transport_error", True
        elif status in (401, 403):
            kind = "source_auth_error"
        elif code.startswith("native_") or "context" in code:
            kind = "fulfillment_unverified"
        elif code == "source_request_limit":
            kind = "capture_limit_reached"
        elif code.startswith("unsupported"):
            kind = "unsupported_source"
        else:
            kind = "source_data_rejected"
    return {"kind": kind, "reason": code, "phase": phase, "outcome": "failure", "retryable": retryable,
            **({"validation_fault": True} if getattr(error, "validation_fault", False) else {})}


def observe(output, target, catalog, start, context, complete, reason, run_id):
    return record_observation(
        str(output) + ".discovery-history.json",
        scope={"provider": PROVIDER, "restaurant_id": target.venue_id, "source_url": target.url, "order_mode": "pickup"},
        categories={key: row["name"] for key, row in catalog["categories"].items()} if catalog else {},
        items=[{"item_id": key, "category_ids": row["category_keys"],
                "fields": {"name": row["name"], "catalog_price_cents": row["catalog_price_cents"],
                           "eligible": row["eligible"]}}
               for key, row in catalog["items"].items()] if catalog else [],
        started_at=start, finished_at=now(), timezone=None, context=context or {"kind": "unverified"},
        complete=complete, stop_reason=reason, diagnostics={"run_id": run_id},
    )


def save_body(output, packet):
    body = packet["body"]
    path = Path(str(output) + ".evidence") / f"{digest(body)}.json"
    if not path.exists():
        reference = atomic_json(path, body)
    else:
        content = path.read_bytes()
        if json.loads(content) != body:
            raise PriorityCommerceError("changed_evidence_body")
        reference = {"path": str(path.resolve()), "sha256": hashlib.sha256(content).hexdigest()}
    route = urlsplit(packet["url"])
    menu_keys = {"orderType", "menuOption", "categoryId", "searchItemId", "date", "time"}
    query = urlencode([(key, value) for key, value in parse_qsl(route.query, keep_blank_values=True)
                       if key in menu_keys or (key == "campaignId" and value == "")])
    public_url = urlunsplit((route.scheme, route.netloc, route.path, query, ""))
    return {**{k: v for k, v in packet.items() if k not in {"body", "url"}},
            "url": public_url, "body_reference": reference}


def scraper(args):
    require_supported(args.order_mode, args.pickup_at)
    target = storefront(args.url)
    output = Path(args.output)
    checkpoint, attempts = paths(output)
    run_id = args.run_id or uuid.uuid4().hex
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", run_id):
        raise PriorityCommerceError("invalid_run_id")
    if args.detail_limit < 1 or args.max_source_requests < 4 or args.max_request_attempts < 1:
        raise PriorityCommerceError("invalid_capture_limits")
    if args.validation_retry_detail and (not args.item_keys or args.detail_limit > 2):
        raise PriorityCommerceError("unbounded_validation_fault")
    fresh(now(), args.max_age_hours)
    client = CamoufoxRestClient(args.server, args.user)
    pacing = Pacing({"request": args.request_delay, "retry": args.retry_delay})
    report = {"provider": PROVIDER, "source_url": target.url, "run_id": run_id,
              "status": "running", "started_at": now(), "stages": []}
    phase = "preflight"
    tab = browser = catalog = context = None
    owns_session = cleaned = False
    validation_fault_pending = args.validation_retry_detail
    with capture_lock(str(output) + ".lock"):
        work = load_checkpoint(checkpoint, schema_version=1, fields={"entries": dict}) or {
            "schema_version": 1, "source_url": target.url, "entries": {},
        }
        if work["source_url"] != target.url:
            raise PriorityCommerceError("checkpoint_identity_mismatch")

        def persist():
            atomic_json(checkpoint, work)
            atomic_json(attempts, report)

        def run_stage(stage, operation):
            nonlocal phase
            phase = stage
            def attempt():
                try:
                    return operation(), None
                except (PriorityCommerceError, requests.RequestException) as error:
                    return None, error
            event = {"phase": stage, "attempts": []}
            report["stages"].append(event)
            def checkpoint_attempt(_, attempt_diagnostics):
                event["attempts"] = attempt_diagnostics
                persist()
            result = run_capture(attempt, lambda pair: classify(pair[1], stage) if pair[1] else
                                 {"outcome": "success"}, checkpoint_attempt,
                                 max_attempts=args.max_request_attempts if stage.endswith("_get") else 1,
                                 pacing=pacing)
            value, error = result.value
            if error:
                raise error
            return value

        def get(url, kind):
            def operation():
                nonlocal validation_fault_pending
                if kind == "detail" and validation_fault_pending:
                    validation_fault_pending = False
                    error = PriorityCommerceError("source_network_error")
                    error.validation_fault = True
                    raise error
                return browser.get(url, kind)
            return run_stage(f"{kind}_get", operation)

        def cleanup():
            nonlocal cleaned
            if owns_session:
                client.close_session(strict=True)
                cleaned = client.current_tab() is None
                if not cleaned:
                    raise PriorityCommerceError("browser_cleanup_unverified")

        persist()
        try:
            require_capture_proxy(client.proxy, "Priority Commerce capture")
            if os.environ.get("CAMOUFOX_PROXY_KIND", os.environ.get("CAMOFOX_PROXY_KIND")) not in ("static", "datacenter"):
                raise PriorityCommerceError("datacenter_proxy_required")
            health = requests.get(args.server.rstrip("/") + "/health", timeout=10).json()
            if health.get("backend") != "official-camoufox" or health.get("headless") is not False:
                raise PriorityCommerceError("official_headed_backend_required")
            if client.current_tab() is not None:
                raise PriorityCommerceError("profile_in_use")
            phase = "browser_open"
            owns_session = True
            tab = client.open_tab(target.url, args.lat, args.lon, "America/Detroit")
            if not client.route_verified:
                raise PriorityCommerceError("proxy_egress_unverified")
            browser = Browser(client, tab, target, pacing, args.max_source_requests)
            phase = "native_prepare"
            initial, venue, context, url = browser.prepare(get)
            if not url:
                phase = "native_prepare"
                raise PriorityCommerceError("native_no_catalog")
            before = browser.proof(context) if context else None
            packet = get(url, "catalog")
            catalog = parse_catalog(packet["body"])
            observe(output, target, catalog, packet["started_at"], context, bool(context),
                    "initial_pickup" if context else "browse_preview", run_id)
            if not context:
                preview = {"provider": PROVIDER, "source_url": target.url, "venue": save_body(output, venue),
                           "catalog": save_body(output, packet), "priced_pickup": False}
                atomic_json(str(output) + ".preview.json", preview)
                raise PriorityCommerceError("native_pickup_closed")
            venue_ref, catalog_ref = save_body(output, venue), save_body(output, packet)
            work["catalog"] = catalog_ref
            work["context"] = context
            successes, rejected = reusable(work, target, catalog, context, args.max_age_hours)
            initial_successes = set(successes)
            unresolved = {}
            report["reuse_rejections"] = rejected
            visible = [key for key, item in catalog["items"].items() if item["eligible"]]
            categories = {cat: [key for key in visible if
                                catalog["items"][key]["membership_states"].get(cat, {}).get("eligible")]
                          for cat in catalog["categories"]}
            if args.item_keys and not set(args.item_keys) <= set(visible):
                raise PriorityCommerceError("requested_membership_unavailable")
            sample = lambda: args.item_keys or sample_categories(categories, mean=args.mean,
                                                                 rng=random.Random(args.sample_seed))[0]
            selection = select(work, visible, successes, sample)
            work["selection"] = selection
            persist()
            for key in selection["pending_keys"][:args.detail_limit]:
                card = catalog["items"][key]
                selected_section = next(key for key in card["category_keys"] if card["membership_states"][key]["eligible"])
                category = catalog["categories"][selected_section]["name"]
                phase = "native_item_open"
                item_before = browser.proof(context)
                route, rendered_price = browser.open_item(category, card, context)
                detail_packet = get(route, "detail")
                detail = parse_detail(detail_packet["body"], route, target, card)
                detail["display_price_cents"] = cents(rendered_price.removeprefix("$").replace(",", "")) if rendered_price else None
                phase = "native_item_close"
                browser.close_item()
                item_after = browser.proof(context)
                receipt = {"source_url": target.url, "context": context, "key": key,
                           "catalog": catalog_ref, "source": save_body(output, detail_packet),
                           "before": item_before, "after": item_after, "value": detail,
                           "egress": client.egress_evidence, "run_id": run_id,
                           "max_age_hours": args.max_age_hours}
                immutable = Path(str(output) + ".receipts") / run_id / f"{digest(key)}.json"
                receipt_reference = atomic_json(immutable, receipt)
                work["entries"][key] = receipt
                if not detail["unresolved_price_rules"]:
                    successes[key] = detail_record(receipt, target, catalog, context, args.max_age_hours)
                else:
                    unresolved[key] = {"value": detail, "receipt_reference": receipt_reference}
                persist()
            terminal = get(url, "catalog")
            final = parse_catalog(terminal["body"])
            if final != catalog:
                raise PriorityCommerceError("inventory_drift")
            after = browser.proof(context)
            observe(output, target, catalog, terminal["started_at"], context, True, "final_pickup", run_id)
            cleanup()
            location = parse_venue(venue["body"], target)
            active = set(selection["selected_keys"]) - set(selection["deferred_keys"])
            progress = capture_progress(active, successes)
            complete = bool(visible) and set(visible) == set(successes)
            publication = {"provider": PROVIDER, "source_url": target.url, "run_id": run_id,
                           "status": "complete" if complete else "partial",
                           "context": context, "venue": venue_ref, "catalog": catalog_ref,
                           "currency": location["currency"], "currency_basis": location["currency_basis"],
                           "final_catalog": save_body(output, terminal), "before": before, "after": after,
                           "selection_proof": {field: initial[field] for field in (
                               "url", "details_modal", "carryout_pressed", "start_enabled", "selected_radio", "observed_at",
                           )},
                           "details": successes, "batch": progress, "selection": selection, "menu_complete": complete,
                           "unresolved_details": unresolved,
                           "restaurant_complete": False, "published_at": now(), "runtime_verified": cleaned,
                           "new_successful": len(set(successes) - initial_successes), "egress": client.egress_evidence}
            phase = "publication_validation"
            validate_publication(publication, target, args.max_age_hours)
            reference = atomic_json(output, publication)
            report.update(status=publication["status"], publication=reference, successful=len(successes),
                          batch_complete=progress["complete"], menu_complete=complete)
            return publication
        except BaseException as error:
            report.update(status="interrupted" if isinstance(error, KeyboardInterrupt) else "failed",
                          diagnostic=classify(error, phase))
            if browser is not None:
                try:
                    state = browser.state()
                    report["failure_native"] = {field: state[field] for field in (
                        "url", "details_modal", "carryout_pressed", "selected_radio",
                        "start_enabled", "browse", "accepted_label",
                    )}
                    observe(output, target, catalog, report["started_at"], context, False, "incomplete", run_id)
                except Exception as secondary:
                    report["observation_error"] = type(secondary).__name__
            raise
        finally:
            if not cleaned:
                try:
                    cleanup()
                except Exception as error:
                    report["cleanup_error"] = type(error).__name__
            report.update(finished_at=now(), cleanup_verified=cleaned,
                          source_requests=browser.requests if browser else 0)
            persist()


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("url")
    p.add_argument("output", type=Path)
    p.add_argument("--user", required=True)
    p.add_argument("--run-id")
    p.add_argument("--server", default="http://localhost:9377")
    p.add_argument("--order-mode", default="pickup")
    p.add_argument("--pickup-at")
    p.add_argument("--item-keys", nargs="+")
    p.add_argument("--detail-limit", type=int, default=1)
    p.add_argument("--max-source-requests", type=int, default=8)
    p.add_argument("--max-request-attempts", type=int, default=2)
    p.add_argument("--max-age-hours", type=float, default=24)
    p.add_argument("--mean", type=float, default=1)
    p.add_argument("--sample-seed", type=int)
    p.add_argument("--validation-retry-detail", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--request-delay", type=float, nargs=2, default=(1, 2))
    p.add_argument("--retry-delay", type=float, nargs=2, default=(3, 6))
    p.add_argument("--lat", type=float, default=42.25)
    p.add_argument("--lon", type=float, default=-83.18)
    return p


def main():
    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    try:
        result = scraper(parser().parse_args())
        print(json.dumps({"status": result["status"], "batch": result["batch"]}))
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(json.dumps({"error": getattr(error, "code", type(error).__name__)}))
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
