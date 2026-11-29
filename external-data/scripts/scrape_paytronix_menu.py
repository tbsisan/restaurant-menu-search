#!/usr/bin/env python3
"""Bounded Paytronix capture, with native verification and durable item receipts."""
import argparse
from pathlib import Path
import signal
import sys
import uuid

import requests

from camoufox_rest_client import CamoufoxRestClient, ProxyVerificationError
from menu_capture_control import Pacing, run_capture
from menu_capture_storage import atomic_json, capture_lock, load_checkpoint
from menu_detail_queue import plan_batch, sample_categories
from paytronix_browser import PaytronixBrowser
from paytronix_contract import PaytronixError, SCHEMA, storefront, validate_context
from paytronix_lifecycle import (
    coverage, is_fresh, now, observe, persist_receipt, reconcile_details, sidecar, validate_publication,
)
from scrape_network_policy import require_capture_proxy


def classify(exc):
    if isinstance(exc, ProxyVerificationError):
        return "proxy_verification_error"
    if isinstance(exc, requests.RequestException):
        code = exc.response.status_code if exc.response is not None else None
        if code == 429:
            return "browser_capacity_unavailable"
        if code in (400, 404, 409, 422, 502):
            return "native_or_browser_context_failure"
        return "browser_transport_error"
    if isinstance(exc, PaytronixError):
        reason = str(exc)
        if reason.startswith("proxy_"):
            return "proxy_verification_error"
        if reason.startswith(("native_", "unbracketed")):
            return "native_context_unverified"
        if reason.startswith("source_http_"):
            code = reason.removeprefix("source_http_")
            if code in ("401", "403"):
                return "source_authorization"
            if code == "0" or code == "429" or code.startswith("5"):
                return "source_transient"
        return "source_data_rejected"
    return "worker_execution_error"


def run(args, client=None, browser_class=PaytronixBrowser):
    url, brand, location = storefront(args.url)
    context = validate_context({"source_url": url, "brand": brand, "location_id": location,
                                "app_id": args.app_id, "mode": "pickup", "schedule": "asap",
                                "schema": SCHEMA, "timezone": args.timezone, "currency": "USD"})
    run_id = args.run_id or uuid.uuid4().hex
    output = Path(args.output)
    if args.detail_limit < 1 or args.samples_per_category < 1 or args.max_attempts not in (1, 2, 3):
        raise ValueError("invalid_capture_settings")
    is_fresh(now(), args.max_age_hours)
    client = client or CamoufoxRestClient(args.server, args.user)
    pacing = Pacing({"retry": tuple(args.retry_delay)})
    pacing.draw("retry")
    started = now()
    report = {"schema_version": 1, "source_url": url, "run_id": run_id,
              "started_at": started, "status": "running", "diagnostics": []}
    catalog = None
    tab = None
    owns_profile = False
    browser = None

    def save():
        atomic_json(sidecar(output, "attempts"), report)
        atomic_json(sidecar(output, "checkpoint"), work)

    def captured(kind, before, item=None):
        item_id = item["id"] if item else None

        def attempt():
            packet = browser.read(kind, item_id)
            if packet.get("status") != 200 or "body" not in packet:
                return PaytronixError(f"source_http_{packet.get('status', 0)}")
            after = browser.require_accepted(detail_id=item_id)
            return persist_receipt(output, context, packet, before, after, item)

        def describe(value):
            if isinstance(value, PaytronixError):
                label = classify(value)
                return {"outcome": "failure", "kind": label, "retryable": label == "source_transient"}
            return {"outcome": "success"}

        def checkpoint(_value, diagnostics):
            events[:] = diagnostics
            save()

        events = []
        report["diagnostics"].append({"capture": kind, "item_id": item_id, "attempts": events})
        result = run_capture(attempt, describe, checkpoint, max_attempts=args.max_attempts, pacing=pacing)
        if isinstance(result.value, PaytronixError):
            raise result.value
        return result.value

    with capture_lock(sidecar(output, "lock")):
        previous = load_checkpoint(sidecar(output, "checkpoint"), schema_version=1)
        if previous and previous["context"] != context:
            raise PaytronixError("checkpoint_context_mismatch")
        work = previous or {"schema_version": 1, "context": context, "receipts": {}, "batch": [], "deferred": []}
        save()
        try:
            require_capture_proxy(client.proxy, "Paytronix capture")
            health = requests.get(client.server + "/health", timeout=5)
            health.raise_for_status()
            if health.json().get("backend") != "official-camoufox" or health.json().get("headless") is not False:
                raise PaytronixError("native_backend_not_headed")
            if client.current_tab():
                raise PaytronixError("native_profile_already_has_tab")
            owns_profile = True
            tab = client.open_tab(url, 42.25, -83.18, args.timezone)
            if not client.route_verified:
                raise PaytronixError("proxy_egress_unverified")
            report["egress"] = client.egress_evidence
            browser = browser_class(client, tab, context, args.native_timeout)
            accepted_before = browser.prepare()
            catalog, catalog_receipt = captured("catalog", accepted_before)
            if not catalog["can_order"]:
                raise PaytronixError("native_location_unavailable")
            observe(output, context, catalog, started, now(), "initial", run_id)
            work["catalog_receipt"] = catalog_receipt
            visible = catalog["items"]
            details = reconcile_details(work["receipts"], context, catalog, args.max_age_hours)
            before_count = len(details)
            prior_successful = {key for key, value in details.items() if not value["unsupported"]}
            if args.item_id:
                if args.item_id not in visible:
                    raise PaytronixError("requested_item_missing")
                work["batch"] = [args.item_id]
                work["deferred"] = []
            else:
                # Any reusable detail already preserves source evidence. Known unsupported
                # rules stay incomplete but do not repeatedly occupy acquisition slots.
                statuses = plan_batch(
                    visible, details,
                    lambda: sample_categories(
                        {row["id"]: row["item_ids"] for row in catalog["categories"]}, details,
                        **({"mean": args.sample_mean} if args.sample_mean else {"count": args.samples_per_category}),
                    )[0], selected_keys=work["batch"], deferred_keys=work["deferred"],
                )
                work["batch"], work["deferred"] = statuses["selected_keys"], statuses["deferred_keys"]
            save()
            pending = [key for key in work["batch"] if key in visible and key not in details and key not in work["deferred"]]
            for key in pending[:args.detail_limit]:
                item = visible[key]
                before = browser.open_detail(item, catalog)
                detail, receipt = captured("detail", before, item)
                details[key], work["receipts"][key] = detail, receipt
                save()
                browser.close_detail()
            final = browser.require_accepted()
            observe(output, context, catalog, final["observed_at"], now(), "final", run_id)
            completion = coverage(catalog, work["batch"], details, work["deferred"])
            publication = {"schema_version": 1, "context": context, "run_id": run_id, "catalog": catalog,
                           "catalog_receipt": catalog_receipt, "batch": work["batch"], "deferred": work["deferred"],
                           "details": details,
                           "receipts": {key: work["receipts"][key] for key in details},
                           "completion": completion, "new_captured": len(details) - before_count,
                           "new_successful": len(set(completion["successful_keys"]) - prior_successful)}
            validate_publication(publication, args.max_age_hours)
            report["publication"] = atomic_json(output, publication)
            report["status"] = "complete" if completion["menu_complete"] else "partial"
        except (Exception, KeyboardInterrupt) as exc:
            interrupted = isinstance(exc, KeyboardInterrupt)
            report.update(status="interrupted" if interrupted else "failed",
                          failure_kind="interrupted" if interrupted else classify(exc),
                          failure_type=type(exc).__name__)
            if isinstance(exc, PaytronixError):
                report["reason"] = str(exc)
            if browser and not interrupted:
                try:
                    report["failure_native"] = browser.observe()
                except (ValueError, requests.RequestException):
                    pass
            observe(output, context, catalog, started, now(), "interrupted" if interrupted else "incomplete", run_id)
            return 130 if interrupted else 2
        finally:
            if owns_profile:
                try:
                    client.close_session(strict=True)
                    if client.current_tab():
                        raise PaytronixError("native_cleanup_unverified")
                except (PaytronixError, requests.RequestException):
                    report.update(status="failed", failure_kind="browser_cleanup_error")
            report["finished_at"] = now()
            save()
    return 0 if report["status"] in ("complete", "partial") else 2


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("url")
    p.add_argument("output")
    p.add_argument("--server", default="http://localhost:9377")
    p.add_argument("--user", default="paytronix-worker")
    p.add_argument("--run-id")
    p.add_argument("--app-id")
    p.add_argument("--timezone", default="America/Detroit")
    p.add_argument("--item-id")
    p.add_argument("--detail-limit", type=int, default=1)
    p.add_argument("--samples-per-category", type=int, default=1)
    p.add_argument("--sample-mean", type=float)
    p.add_argument("--native-timeout", type=float, default=20)
    p.add_argument("--max-attempts", type=int, default=2)
    p.add_argument("--retry-delay", type=float, nargs=2, default=(2, 4))
    p.add_argument("--max-age-hours", type=float, default=24)
    return p


if __name__ == "__main__":
    def interrupt(*_):
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, interrupt)
    sys.exit(run(parser().parse_args()))
