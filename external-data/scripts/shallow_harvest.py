"""Inventory-only pickup jobs for the shared supervisor. No full-menu checkpoints are used."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import importlib
import json
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import time
import traceback
from types import SimpleNamespace
from urllib.parse import urlsplit
import uuid

from camoufox_rest_client import BrowserProfileError, PROFILE_FAILURE_EXIT_CODE
import grubhub_control_evidence as gh_evidence
import menu_challenge_watch as access
import shallow_dialogs
from harvest_location import valid_point
from menu_capture_storage import atomic_json, capture_lock
from menu_harvest_orchestrator_core import (
    HarvestProvider, browser_worker_receipt, close_current_tab_only, datacenter_profile_ids,
    iso, profile_tabs, run_dispatch,
)
from plan_shallow_pilot import QUOTAS, read_rows
from prepared_food_reviews import on_hold
from restaurant_status_reviews import retired_target
from restaurant_address_matching import compare_streets
from resolve_proxy_env import load_export_file, resolve_profile
from scrape_network_policy import require_resolved_route


LOOKAHEAD_PROVIDERS = ("doordash", "ubereats", "toast", "grubhub")
ORDERING_UNAVAILABLE_REASONS = (
    "delivery_only", "menu_unavailable", "inactive_listing", "pickup_closed_now",
    "pickup_preorder_only", "grubhub_listing_unavailable", "toast_page_not_found",
)


def validated_provider_url(provider, value):
    url = urlsplit(value)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.port:
        raise ValueError("Invalid branch or location")
    domains = {"doordash": "doordash.com", "ubereats": "ubereats.com", "grubhub": "grubhub.com",
               "toast": "toasttab.com", "clover": "clover.com", "beyondmenu": "beyondmenu.com"}
    host = url.hostname
    if host not in {domains[provider], "www." + domains[provider]}:
        if not ((provider == "toast" and host in ("order.toasttab.com", "toast.app"))
                or (provider == "clover" and host.endswith(".cloveronline.com"))):
            raise ValueError("Unexpected provider host")
    return url


def validate_target(t):
    if t["provider"] not in QUOTAS or not re.fullmatch(r"[A-Za-z0-9_-]+", t["canonical_id"]):
        raise ValueError("Invalid shallow target")
    validated_provider_url(t["provider"], t["url"])
    if not t["name"] or not valid_point(t["latitude"], t["longitude"]):
        raise ValueError("Invalid branch or location")


def load_targets(path):
    seen = set()
    targets = []
    for t in read_rows(path):
        validate_target(t)
        if t["canonical_id"] in seen:
            raise ValueError("Use one provider per restaurant in a shallow manifest")
        seen.add(t["canonical_id"])
        targets.append(SimpleNamespace(key=t["canonical_id"], name=t["name"], city=t["city"], row=t))
    if not targets:
        raise ValueError("Empty shallow manifest")
    return targets


def evidence(root, relative):
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file() or not path.stat().st_size:
        raise ValueError("Missing inventory evidence")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inventory_valid(doc):
    return (doc.get("inventory_complete") is True and isinstance(doc.get("items"), list)
            and bool(doc["items"]) and all(isinstance(item, dict) and isinstance(item.get("name"), str)
                                           and item["name"].strip() for item in doc["items"]))


def has_delivery_prices(doc):
    return (doc.get("price_basis") == "delivery" or (doc.get("fulfillment") or {}).get("mode") == "delivery"
            or any(i.get("order_mode") == "delivery" for i in doc.get("items") or []))


def unverified_catalog(doc, target):
    """Require provider-specific branch evidence before retaining an unverified menu."""
    if (doc.get("ordering_notice") or "pickup_unverified" not in doc.get("review_flags", [])
            or (doc.get("fulfillment") or {}).get("verified") or doc.get("pickup_schedule")):
        return False
    restaurant = doc.get("restaurant") or {}
    if target["provider"] == "toast":
        from shallow_toast import catalog_branch_verified
        return catalog_branch_verified(doc, target)
    if target["provider"] == "clover":
        from clover_observation_history import source_identity
        kind, requested = source_identity(target["url"])
        mid = restaurant.get("id")
        return (bool(mid) and restaurant.get("store_id") == mid
                and (not target.get("store_id") or target["store_id"] == mid)
                and doc.get("source_url") == target["url"]
                and (requested == restaurant.get("slug") or (kind == "id" and requested == mid))
                and doc.get("fulfillment") == {"verified": False, "mode": "unknown"})
    return False


def delivery_catalog(doc, target):
    """Delivery menus are searchable but cannot supply pickup prices or availability."""
    restaurant = doc.get("restaurant") or {}
    if target["provider"] == "ubereats":
        from ubereats_capture import store_id_from_url
        store_id = store_id_from_url(target["url"])
        notice = "Too far to deliver"
    elif target["provider"] == "grubhub":
        from grubhub_capture_control import restaurant_identity
        store_id = restaurant_identity(target["url"])
        notice = "Delivery only"
    else:
        return False
    return (bool(store_id) and target.get("store_id") in (None, store_id)
            and restaurant.get("platform_restaurant_id") == store_id
            and restaurant.get("url") == doc.get("source_url") == target["url"]
            and doc.get("ordering_notice") == notice
            and doc.get("fulfillment") == {"mode": "delivery", "verified": False}
            and not doc.get("pickup_schedule") and not doc.get("pickup_calendar")
            and all(i.get("order_mode") == "delivery" and i.get("order_mode_verified") is False
                    and i.get("item_id") for i in doc["items"]))


def completed(path, target):
    """A shallow job can supply a catalog without proving pickup."""
    if not path.is_file():
        return False
    try:
        doc = json.loads(path.read_text())
        if (doc["target"] != target or not inventory_valid(doc)
                or doc["raw_sha256"] != evidence(path.parent, doc["raw_path"])):
            return False
        if doc.get("scope") == "pickup_inventory" and has_delivery_prices(doc):
            return False
        if doc["scope"] == "catalog_only":
            if doc.get("ordering_status") == "delivery_catalog":
                return (delivery_catalog(doc, target) and doc["order_mode"] == "catalog_only"
                        and doc["order_mode_verified"] is False and doc["price_basis"] == "delivery"
                        and all(i["ordering_status"] == "delivery_catalog" and i["available"] is False
                                for i in doc["items"]))
            if doc.get("ordering_status") == "pickup_unverified":
                return (unverified_catalog(doc, target) and doc["order_mode"] == "catalog_only"
                        and doc["order_mode_verified"] is False
                        and all(item["ordering_status"] == "pickup_unverified" and item["available"] is None
                                for item in doc["items"]))
            return (doc["order_mode"] == "catalog_only" and doc["order_mode_verified"] is False
                    and doc["ordering_status"] == "ordering_unavailable" and bool(doc["ordering_notice"].strip())
                    and all(item["ordering_status"] == "ordering_unavailable" and item["available"] is False
                            for item in doc["items"]))
        return (doc["scope"] == "pickup_inventory" and doc.get("order_mode", "pickup") == "pickup"
                and doc.get("order_mode_verified", True) is True and not doc.get("ordering_notice")
                and doc.get("ordering_status", "pickup_verified") == "pickup_verified")
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return False


def route_environment(args):
    resolved = resolve_profile(json.loads(args.pool.read_text()), json.loads(args.profile_map.read_text()),
                               args.profile_id, load_export_file(args.secrets))
    require_resolved_route(resolved, "Shallow pickup worker")
    if resolved["CAMOFOX_PROXY_KIND"] not in {"static", "datacenter"}:
        raise ValueError("Shallow pilot requires datacenter routes")
    resolved["CAMOFOX_PROXY_GEO_MODE"] = "session-location"
    return {**resolved, **{k.replace("CAMOFOX_", "CAMOUFOX_", 1): v for k, v in resolved.items()}}


def provider_listing(doc, provider):
    """Keep storefront fields separate from the registry inputs, including on Grubhub."""
    restaurant = doc.get("restaurant") or {}
    name = restaurant.get("listed_name")
    address = restaurant.get("listed_address")
    if provider != "grubhub":
        name = name or restaurant.get("name")
        address = address or restaurant.get("location") or restaurant.get("address")
    street = None
    if isinstance(address, dict):
        street = address.get("streetAddress") or address.get("address1")
        parts = [street, address.get("address2"), address.get("addressLocality") or address.get("city"),
                 address.get("addressRegion") or address.get("state") or address.get("region"),
                 address.get("postalCode") or address.get("zip")]
        address = (address.get("displayAddress") or address.get("address")
                   or ", ".join(str(part) for part in parts if part))
    if not isinstance(address, str):
        address = ""
    if not isinstance(street, str) or not street:
        street = address.split(",")[0]
    return {"provider_name": name or "", "provider_address": address, "provider_street": street}


def review_branch(doc, target):
    """Retain differing street evidence for review without discarding a verified store."""
    address = provider_listing(doc, target["provider"])["provider_street"]
    if not address or not target.get("street"):
        return
    result = compare_streets(target["street"], address.split(",")[0], city=target.get("city", ""))
    if set(result.conflicting).intersection({"number", "name"}):
        doc.setdefault("review_flags", []).append("provider_street_differs")


def prepare_publication(attempt, target, doc, duration, finished_at):
    """Validate and annotate a capture without modifying its on-disk evidence."""
    root = attempt.parent.parent
    digest = evidence(attempt, doc["raw_path"])
    valid = inventory_valid(doc)
    review_branch(doc, target)
    catalog = doc.get("scope") == "catalog_only"
    status = "pickup_verified"
    if catalog:
        status = doc.get("ordering_status", "ordering_unavailable")
        if (doc.get("fulfillment") or {}).get("verified") or doc.get("pickup_schedule"):
            raise ValueError("Conflicting catalog evidence")
        if status == "delivery_catalog":
            if not delivery_catalog(doc, target):
                raise ValueError("Missing delivery catalog evidence")
        elif status == "pickup_unverified":
            if not unverified_catalog(doc, target):
                raise ValueError("Missing unverified pickup catalog evidence")
        elif (status != "ordering_unavailable" or target["provider"] not in {"clover", "beyondmenu"}
              or not (doc.get("ordering_notice") or "").strip()):
            raise ValueError("Missing or conflicting unavailable catalog evidence")
        for item in doc.get("items") or []:
            item.setdefault("catalog_available", item.get("available"))
            item.update(available=None if status == "pickup_unverified" else False, ordering_status=status)
    elif (doc.get("ordering_notice") or doc.get("ordering_status", "pickup_verified") != "pickup_verified"
          or has_delivery_prices(doc)):
        raise ValueError("Unavailable ordering notice on a pickup inventory")
    doc.update(target=target, scope="catalog_only" if catalog else "pickup_inventory",
               order_mode="catalog_only" if catalog else "pickup", order_mode_verified=not catalog,
               ordering_status=status, item_details_requested=False,
               price_basis="delivery" if status == "delivery_catalog" else "displayed", raw_sha256=digest,
               duration_seconds=duration, finished_at=finished_at)
    doc["raw_path"] = str((attempt / doc["raw_path"]).relative_to(root))
    if not valid:
        doc["inventory_complete"] = False
    return valid


def publish(attempt, target, doc, duration, finished_at):
    valid = prepare_publication(attempt, target, doc, duration, finished_at)
    atomic_json(attempt.parent.parent / "menu.json" if valid else attempt / "partial.json", doc)
    return valid


def _toast_failure(attempt, fallback):
    try:
        discovery = json.loads((attempt / "toast.json.discovery.json").read_text())
        pages = discovery["snapshot"]["toast_app"]["pages"]
        if any(page["count"] < page["total"] for page in pages):
            return "toast_partial_catalog"
        if discovery["coverage"]["reasons"] == ["toast_app_pickup_unverified"]:
            return "toast_pickup_unverified"
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return fallback


def failure_kind(attempt, fallback):
    """Prefer the provider's structured stage failure over a generic subprocess error."""
    for path in attempt.rglob("*.attempts.json"):
        try:
            data = json.loads(path.read_text())
            # BeyondMenu stores the final outcome in the top-level diagnostic.
            # Missing controls alone still require review.
            if (data.get("status") == "failed"
                    and data.get("diagnostic", {}).get("kind") == "ordering_unavailable"):
                return "ordering_unavailable"
            stages = [data, *data.get("stages", {}).values()]
            for stage in reversed(stages):
                attempts = stage.get("attempts") or []
                if attempts and attempts[-1].get("kind"):
                    kind = attempts[-1]["kind"]
                    if kind == "toast_interaction_error":
                        return _toast_failure(attempt, kind)
                    return kind
        except (ValueError, KeyError, TypeError, AttributeError, OSError):
            continue
    # Older browser CLIs sometimes exit before writing a stage receipt.
    log = attempt / "worker.log"
    if log.is_file():
        with log.open("rb") as f:
            f.seek(max(0, log.stat().st_size - 16384))
            text = f.read().lower()
        if b"challenge timed out" in text:
            return "challenge_timeout"
        if b"grubhub restaurant identity mismatch" in text:
            return "grubhub_branch_mismatch"
        if any(s in text for s in (b"pickup_unavailable", b"pickup is unavailable", b"pickup is not available")):
            return "pickup_unavailable"
        if b"grubhub pickup unavailable: this location is delivery-only" in text:
            return "delivery_only"
        if b"grubhub menu unavailable: this menu isn't available right now" in text:
            return "menu_unavailable"
        if b"504 server error" in text and b"close_known_modals" in text and b"/click" in text:
            return "modal_dismissal_timeout"
        if b"native wheel did not move the document" in text:
            return "menu_scroll_stalled"
        if b"order mode did not settle to pickup" in text:
            return "pickup_control_missing" if b"offered=none" in text else "pickup_selection_unverified"
        if b"pickup mode mismatch" in text:
            return "pickup_mode_mismatch"
        if b"doordash feed identity mismatch" in text:
            return "store_feed_mismatch"
        if b"doordash store path or id mismatch" in text:
            return "store_path_or_id_mismatch"
        if b"504 server error" in text and b"/tabs" in text:
            return "browser_service_timeout"
        if b"no supported beyondmenu scheduling choice" in text:
            return "unsupported_scheduling_choice"
        if b"ordercontrolstimeout" in text:
            return "order_controls_timeout"
        if b"incomplete uber eats inventory" in text:
            return "inventory_incomplete"
        if b"timeout" in text and b"timed out" in text:
            return "timeout"
    return fallback


def empty_menu_stall(receipt):
    """Only an empty DoorDash fallback on the same menu can earn a stall retry."""
    metrics = receipt.get("metrics", {})
    return (receipt.get("target", {}).get("provider") == "doordash"
            and receipt.get("status") == "incomplete"
            and receipt.get("failure_kind") == "menu_scroll_stalled"
            and metrics.get("placements") == 0 and not metrics.get("cleanup_failed")
            and not metrics.get("ordering_availability"))


def retryable_stall(receipt):
    reload = receipt.get("metrics", {}).get("scroll_reload", {})
    return (empty_menu_stall(receipt) and reload.get("outcome") == "scroll_stalled"
            and reload.get("same_menu") is True and reload.get("observed_item_count") == 0)


def run_worker(args):
    attempt = args.attempt.resolve()
    root = attempt.parent.parent
    started = time.monotonic()
    status, failure, code = "failed", None, 1
    notice = None
    calendar = {}
    target = json.loads((attempt / "target.json").read_text())
    owned = False
    metrics = {}
    stage = "target"
    try:
        validate_target(target)
        if retired_target(target):
            raise ValueError("Retired listing")
        if on_hold(target):
            raise ValueError("Prepared menu on hold")
        if (root.name, root.parent.name) != (target["canonical_id"], target["provider"]):
            raise ValueError("Wrong target directory")
        stage = "browser"
        with capture_lock(root / "capture.lock"):
            os.environ.update(route_environment(args))
            if profile_tabs(args.profile_id):
                raise RuntimeError("Profile busy")
            owned = True
            stage = "capture"
            adapter = importlib.import_module("shallow_" + target["provider"])
            enabled = getattr(args, "lookahead", False)
            provider = target["provider"]
            options = {"lookahead": True} if enabled and provider in ("doordash", "grubhub") else {}
            with shallow_dialogs.reviewing(attempt):
                doc = adapter.capture(target, attempt, args.profile_id, **options)
            if access.latest(access.current(args.profile_id)).get("event") in access.TERMINAL:
                # A background check may finish while the provider is parsing.
                raise access.AccessStop()
            if (enabled and provider in ("toast", "ubereats", "grubhub") and doc.get("inventory_complete")
                    and doc.get("scope") != "catalog_only"):
                stage = "calendar"
                import shallow_lookahead as calendars
                doc["pickup_calendar"] = calendars.collect(
                    provider, calendars.from_menu, target, doc, attempt / doc["raw_path"])
            calendar = doc.get("pickup_calendar", {})
            if calendar:
                days = calendar["days"]
                metrics["pickup_calendar"] = dict(days=len(days), reason=calendar.get("reason"),
                    offered=sum(day["signal"] == "offered" for day in days.values()),
                    clock_conflicts=sum(bool(day.get("clock_conflict")) for day in days.values()))
            stage = "publication"
            metrics["placements"] = len(doc["items"])
            if provider == "doordash" and doc.get("scroll_reload"):
                metrics["scroll_reload"] = doc["scroll_reload"]
            if provider == "doordash" and doc.get("mosaic_failure"):
                metrics["mosaic_failure"] = doc["mosaic_failure"]
            if provider == "grubhub" and doc.get("control_reload"):
                metrics["control_reload"] = doc["control_reload"]
            if provider == "grubhub" and doc.get("branch_recovery"):
                metrics.update(branch_recovery=doc["branch_recovery"], redirected_from=doc["redirected_from"])
            if provider == "grubhub" and doc.get("pickup_reset"):
                metrics["pickup_reset"] = doc["pickup_reset"]
            if provider == "grubhub" and doc.get("public_pin_applied"):
                metrics["public_pin_applied"] = True
            if provider == "grubhub" and doc.get("overlap_resolution"):
                metrics["inventory_resolution"] = doc["overlap_resolution"]["reason"]
            toast_notice = provider == "toast" and doc.get("ordering_status") in (
                "menu_unavailable", "toast_page_not_found")
            if toast_notice:
                metrics["toast_menu_mode"] = doc["toast_menu_mode"]
            if toast_notice or (provider == "doordash" and doc.get("ordering_status") in (
                    "inactive_listing", "menu_unavailable", "ordering_unavailable")):
                failure = doc["ordering_status"]
                notice = {"availability": failure, "banner": doc["ordering_notice"],
                          "raw_sha256": evidence(attempt, doc["raw_path"]), "raw_path": doc["raw_path"]}
            elif publish(attempt, target, doc, round(time.monotonic()-started, 2), iso()):
                status, code = "complete", 0
                if doc["scope"] == "catalog_only":
                    status = "catalog_only"
                    metrics["ordering_availability"] = {"status": doc["ordering_status"],
                        "banner": doc.get("ordering_notice"), "observed_at": doc["finished_at"]}
            else:
                status, failure = "incomplete", "incomplete_inventory"
                metrics["partial_sha256"] = evidence(attempt, "partial.json")
                if provider == "grubhub" and doc.get("inventory_issue"):
                    failure = doc["inventory_issue"]
                    for field in ("conflicting_prices", "unverified_catalog_items", "retail_inventory", "scroll_budget"):
                        if doc.get(field):
                            metrics[field] = doc[field]
                if doc.get("stop_reason") == "scroll_stalled":
                    failure = "menu_scroll_stalled"
                if target["provider"] == "toast" and doc.get("count_review"):
                    failure = "toast_partial_catalog"
                    metrics["count_review"] = doc["count_review"]
    except (Exception, SystemExit) as exc:
        traceback.print_exc()
        metrics["failure_stage"] = stage
        failure = failure_kind(attempt, type(exc).__name__)
        if (target["provider"] == "grubhub" and isinstance(exc, gh_evidence.VisitFailure)
                and failure != "challenge_timeout"):
            failure = exc.reason
            file = gh_evidence.RAW / gh_evidence.ARTIFACT
            metrics["grubhub_controls"] = dict(state=exc.state, raw_path=str(file),
                                               raw_sha256=evidence(attempt, file))
            if failure in gh_evidence.NOTICES:
                notice = dict(availability=failure, banner=gh_evidence.NOTICES[failure])
        if (target["provider"] == "ubereats" and isinstance(exc, subprocess.CalledProcessError)
                and exc.returncode == 2 and failure != "challenge_timeout"):
            from shallow_ubereats import failed_ordering_notice, menu_http_failure, scheduled_pickup_failure
            notice = failed_ordering_notice(attempt, target)
            if notice:
                failure = "ordering_unavailable"
            elif http_status := menu_http_failure(attempt, target):
                metrics["menu_http_status"] = http_status
                failure = "http_error"
            else:
                failure = scheduled_pickup_failure(attempt, target) or failure
        if isinstance(exc, BrowserProfileError) or getattr(exc, "returncode", None) == PROFILE_FAILURE_EXIT_CODE:
            code = PROFILE_FAILURE_EXIT_CODE
    finally:
        context = access.current(args.profile_id)
        observation = access.latest(context)
        if context and failure == "challenge_timeout" and observation.get("event") not in access.TERMINAL:
            # The provider's own wait can finish while the shared observation
            # is interrupted by a navigation. Do not give it another minute.
            access.Watch(context).record_stop("unresolved", kind="provider_timeout")
            observation = access.latest(context)
        if observation.get("event") in access.TERMINAL:
            failure = access.failure_kind(observation["event"])
            status, code = "failed", access.EXIT_BLOCKED
        elif context and calendar.get("http_status") in (401, 403, 429):
            # The last, optional request was refused. Keep the completed inventory
            # and still notify the operator and stop dispatch under the access policy.
            access.Watch(context).record_stop(calendar["reason"], kind="pickup_calendar",
                                              http_status=calendar["http_status"])
        if owned:
            try:
                close_current_tab_only(args.profile_id)
            except Exception:
                traceback.print_exc()
                metrics["cleanup_failed"] = True
        metrics.update(failure_kind=failure, inventory_complete=not code,
                       duration_seconds=round(time.monotonic()-started, 2))
        if (failure in ("ordering_unavailable", *ORDERING_UNAVAILABLE_REASONS)
                and code != PROFILE_FAILURE_EXIT_CODE):
            status = "ordering_unavailable"
            if failure == "menu_unavailable" and not notice:
                notice = {"availability": failure, "banner": "This menu isn't available right now"}
            elif failure == "delivery_only":
                notice = {"availability": failure, "banner": "Delivery only"}
            metrics["ordering_availability"] = {"observed_at": iso(), **(notice or {}), "status": status}
        if context and owned:
            review = (status in ("failed", "incomplete") and code != PROFILE_FAILURE_EXIT_CODE
                      and observation.get("event") not in access.TERMINAL)
            if dialog := shallow_dialogs.read(attempt, context, discard=not review):
                metrics["dialog_review"] = dialog
        receipt = browser_worker_receipt(code, metrics, bool(code) and status != "ordering_unavailable")
        receipt.update(status=status, target=target, failure_kind=receipt["metrics"]["failure_kind"],
                       duration_seconds=metrics["duration_seconds"])
        atomic_json(attempt / "result.json", receipt)
    return code


def record_spacing(state, job, provider):
    """Persist one delay per launch, including unfinished visits and batch transitions."""
    pacing = state.get("shallow_pacing", {})
    spacing = pacing.get("provider_spacing_seconds", {}).get(provider, pacing.get("spacing_seconds"))
    if spacing:
        delay = round(random.uniform(*spacing), 3)
        due = datetime.now(timezone.utc) + timedelta(seconds=delay)
        job["spacing_seconds"] = delay
        state.setdefault("provider_due", {})[provider] = due.isoformat()


def adapter(provider, group, args):
    def path(t, mode):
        return args.output_dir / provider / t.key / "menu.json"

    def launch(profile, t, mode, mean, state):
        job_id = uuid.uuid4().hex[:12]
        output = path(t, mode)
        attempt = output.parent / "attempts" / job_id
        attempt.mkdir(parents=True, mode=0o700)
        atomic_json(attempt / "target.json", t.row)
        log = attempt / "worker.log"
        command = [sys.executable, str(Path(__file__).resolve()), "--profile-id", profile,
                   "--attempt", str(attempt), "--pool", str(args.pool),
                   "--profile-map", str(args.profile_map), "--secrets", str(args.secrets)]
        if getattr(args, "lookahead", False) and provider in LOOKAHEAD_PROVIDERS:
            command.append("--lookahead")
        with log.open("w") as sink:
            proc = subprocess.Popen(command, stdout=sink, stderr=subprocess.STDOUT, start_new_session=True)
        job = {"job_id": job_id, "pid": proc.pid, "profile_id": profile, "mode": mode,
               "started_at": iso(), "output": str(output), "done_file": str(attempt / "result.json"),
               "log": str(log), "status": "running"}
        record_spacing(state, job, provider)
        state["jobs"][job_id] = job
        return job

    return HarvestProvider(name=provider, modes=("pickup",), load_targets=lambda: group,
        completed=lambda targets: {(t.key, "pickup") for t in targets if completed(path(t, "pickup"), t.row)},
        recent=lambda targets, cooldown: set(), output_path=path, launch=launch)


def dispatch(args):
    if not args.shallow_manifest or not args.output_dir:
        raise ValueError("--shallow needs --shallow-manifest and a separate --output-dir")
    if set(args.providers) - QUOTAS.keys():
        raise ValueError("Unsupported shallow provider")
    if (args.order_mode == "delivery" or args.clover_order_mode != "pickup" or args.beyondmenu_order_mode != "pickup"
            or args.grubhub_max_option_items or args.ubereats_max_option_items or args.beyondmenu_max_option_items):
        raise ValueError("Shallow inventories require pickup and cannot select option work")
    args.output_dir = args.output_dir.resolve() / "shallow"
    args.state = args.output_dir / "state.json"
    targets = [t for t in load_targets(args.shallow_manifest) if not on_hold(t.row) and not retired_target(t.row)]
    if not targets:
        print("All listings in this manifest are retired or on hold for prepared menu review.")
        return 0
    providers = []
    for provider in dict.fromkeys(args.providers):
        group = [t for t in targets if t.row["provider"] == provider]
        if group:
            providers.append(adapter(provider, group, args))
    if not providers:
        raise ValueError("No requested providers in manifest")
    if args.run and not args.status:
        allowed = datacenter_profile_ids(args.profile_map, None, pool_path=args.pool)
        if set(args.profile_id or []) - set(allowed):
            raise ValueError("Shallow pilot requires configured datacenter profiles")
    return run_dispatch(args, providers, namespaced=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Internal worker for orchestrate_menu_harvests.py --shallow")
    for arg in ("attempt", "pool", "profile-map", "secrets"):
        parser.add_argument("--" + arg, type=Path, required=True)
    parser.add_argument("--profile-id", required=True)
    parser.add_argument("--lookahead", action="store_true")
    raise SystemExit(run_worker(parser.parse_args()))
