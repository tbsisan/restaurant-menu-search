"""Inspect one branch's scheduling calendar, or replay a saved check."""
from __future__ import annotations

import argparse
import gzip
import ipaddress
import json
import re
import sys
from contextlib import contextmanager
from datetime import date, datetime
from importlib import import_module
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from marketplace_discovery.engine import resolve_datacenter_proxy

PROVIDERS = ("doordash", "grubhub", "clover", "toast")
LOCAL = ZoneInfo("America/Detroit")
SCHEMA = 1
CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def adapter(provider):
    if provider not in PROVIDERS:
        raise ValueError("Unsupported pickup provider")
    return import_module(f"{provider}_pickup_lookahead")


def branch(provider, url, expected=None):
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.netloc.lower() != parts.hostname:
        raise ValueError("Use the HTTPS storefront URL without credentials or a port")
    # Ignore referral, tracking and existing order settings. Each adapter verifies pickup.
    url = parts._replace(query="", fragment="").geturl()
    store_id = adapter(provider).store_id_from_url(url)
    if not isinstance(store_id, str) or not store_id or (expected is not None and expected != store_id):
        raise ValueError("Store ID does not match the storefront URL")
    return url, store_id


@contextmanager
def verified_page(route, *, viewport=None):
    proxy, meta = resolve_datacenter_proxy(route)
    if meta["proxy_kind"] not in {"static", "datacenter"}:
        raise ValueError("A static datacenter route is required")
    expected = ipaddress.ip_address(urlsplit(proxy["server"]).hostname)
    from camoucat.sync_api import Camoucat

    with Camoucat(headless=True, humanize=True, os="windows", proxy=proxy, geoip=True) as browser:
        settings = {} if viewport is None else {"viewport": {"width": viewport[0], "height": viewport[1]}}
        page = browser.new_page(**settings, locale="en-US", timezone_id=LOCAL.key,
                                geolocation={"latitude": 42.205, "longitude": -83.24},
                                permissions=["geolocation"])
        response = page.goto("https://api.ipify.org?format=json", timeout=18000)
        if not response or not response.ok:
            raise RuntimeError("Could not confirm datacenter egress")
        actual = ipaddress.ip_address(json.loads(page.locator("body").inner_text())["ip"])
        if actual != expected:
            raise RuntimeError("Datacenter egress mismatch")
        yield page


def validate_period(period):
    start, end, offset = period["start"], period["end"], period["end_day_offset"]
    if (not CLOCK.fullmatch(start) or not CLOCK.fullmatch(end) or type(offset) is not int
            or offset not in (0, 1) or (offset == 0 and end <= start)):
        raise ValueError("Invalid local pickup period")


def _options(provider, mode, toast_guid, toast_host):
    """Validate and bind mode and independent merchant identity on both paths."""
    if mode != "pickup" and not (mode == "delivery" and provider == "doordash"):
        raise ValueError("Only DoorDash supports a separate delivery check")
    if toast_guid is not None and (provider != "toast" or not adapter("toast").valid_guid(toast_guid)):
        raise ValueError("Use a registry restaurant GUID with Toast only")
    if toast_host is not None and (not toast_guid or not adapter("toast").valid_host(toast_host)):
        raise ValueError("Use a known merchant hostname together with the Toast registry GUID")
    if toast_guid is not None:
        return {"expected_guid": toast_guid, "expected_host": toast_host}
    return {"mode": mode} if mode == "delivery" else {}


def _expected(receipt, key, supplied):
    recorded = receipt.get(key)
    if supplied is not None and recorded is not None and supplied != recorded:
        raise ValueError(f"{key} conflicts with the original check")
    return recorded if supplied is None else supplied


def interpret(receipt, *, toast_guid=None, toast_host=None):
    """Always derive the answer from the evidence, including on replay."""
    if receipt["schema_version"] != SCHEMA or receipt["timezone"] != LOCAL.key:
        raise ValueError("Unsupported pickup receipt")
    provider, store_id = receipt["provider"], receipt["store_id"]
    if not store_id:
        raise ValueError("Missing store ID")
    branch(provider, receipt["url"], store_id)
    day = date.fromisoformat(receipt["day"])
    observed = datetime.fromisoformat(receipt["observed_at"])
    if observed.tzinfo is None or observed.astimezone(LOCAL).date() > day:
        raise ValueError("Receipt needs a dated observation on or before the requested day")
    mode = receipt["mode"]
    options = _options(provider, mode, _expected(receipt, "toast_guid", toast_guid),
                       _expected(receipt, "toast_host", toast_host))
    if provider == "doordash" and mode != receipt["evidence"].get("mode", "pickup"):
        raise ValueError("Receipt and calendar modes disagree")
    result = adapter(provider).interpret(receipt["evidence"], store_id, day, **options)
    signal, starts = result["signal"], result["starts"]
    if (signal not in ("offered", "disabled", "not_listed", "unknown") or not result["reason"]
            or not isinstance(starts, list) or bool(starts) != (signal == "offered")
            or any(not CLOCK.fullmatch(t) for t in starts)
            or (result.get("windows") and not starts)):
        raise ValueError("Inconsistent pickup evidence")
    for key in ("hours", "windows"):
        for period in result.get(key, []):
            validate_period(period)
    # Only the exact times are orderable. Do not fill breaks or infer operating hours.
    starts = sorted(set(starts))
    return {**result, "starts": starts, "slot_count": len(starts),
            "first_start": starts[0] if starts else None, "last_start": starts[-1] if starts else None}


def _comparison_days(provider, day, days):
    if days and provider not in ("doordash", "toast"):
        raise ValueError("Comparison dates require DoorDash or Toast")
    if day in days or len(set(days)) != len(days):
        raise ValueError("Choose distinct dates")


def _evaluate(receipt, **identity):
    """Rebuild every summary from one capture. Ignore previously cached results."""
    days = [date.fromisoformat(d) for d in receipt.get("comparison_days", [])]
    _comparison_days(receipt["provider"], date.fromisoformat(receipt["day"]), days)
    receipt["result"] = interpret(receipt, **identity)
    receipt.pop("comparisons", None)
    if days:
        receipt["comparisons"] = {
            d.isoformat(): interpret({**receipt, "day": d.isoformat()}, **identity) for d in days
        }


def _check_service_retry(paths, store_id, day, now, options):
    """Use supplied check history, including compressed multi-date observations."""
    history = []
    for path in paths:
        with (gzip.open if path.suffix == ".gz" else open)(path, "rt", encoding="utf-8") as stream:
            prior = json.load(stream)
        if (prior["provider"] != "toast" or prior["mode"] != "pickup" or prior["store_id"] != store_id
                or (prior.get("day") != str(day) and str(day) not in prior.get("days", {}))):
            raise ValueError("Prior check must cover this Toast branch and date")
        branch("toast", prior["url"], store_id)
        for field, key in (("toast_guid", "expected_guid"), ("guid", "expected_guid"),
                           ("toast_host", "expected_host")):
            _expected(prior, field, options.get(key))
        observed = datetime.fromisoformat(prior["observed_at"])
        if observed.tzinfo is None or observed > now:
            raise ValueError("Prior check requires a valid, offset-aware observation time")
        history.append((observed, prior["evidence"]))
    visits = [stamp for stamp, _ in history]
    if not all(adapter("toast").service_retry_eligible(
            evidence, store_id, day, now=now, previous_visits=visits, **options)
            for _, evidence in history):
        raise ValueError("No eligible Toast service-period retry at this time")


def check(provider, day, url, *, route, output, store_id=None, toast_guid=None, toast_host=None,
          mode="pickup", comparison_days=(), compare_layout=False, retry_from=()):
    url, store_id = branch(provider, url, store_id)
    options = _options(provider, mode, toast_guid, toast_host)
    _comparison_days(provider, day, comparison_days)
    now = datetime.now(LOCAL)
    if min((day, *comparison_days)) < now.date():
        raise ValueError("Use replay for past dates")
    if retry_from:
        if provider != "toast" or not toast_guid:
            raise ValueError("Service retries need Toast and an independent registry GUID")
        _check_service_retry(retry_from, store_id, day, now, options)
    if compare_layout and (provider not in ("doordash", "toast") or mode != "pickup"):
        raise ValueError("Layout comparison requires a DoorDash or Toast pickup check")
    if output.exists():
        raise FileExistsError(f"Choose a new output directory: {output}")

    def visit(dest, **settings):
        with verified_page(route, **settings) as page:
            return capture_on_page(page, provider, day, url, store_id, dest, toast_guid=toast_guid,
                                   toast_host=toast_host, mode=mode, comparison_days=comparison_days)

    if not compare_layout:
        return visit(output)
    first = visit(output, viewport=(1280, 800))
    evidence = first["evidence"]
    reader = adapter(provider)
    compare = (reader.should_compare_layout(evidence) if provider == "doordash" else
               reader.needs_profile_check(evidence, store_id, day, **options))
    if compare and not evidence.get("navigation_wait"):
        # Never overwrite a result or merge evidence from separate profiles.
        second = visit(output / "narrow", viewport=(415, 835))
        first["narrow"] = _summary(second)
    return first


def capture_on_page(page, provider, day, url, store_id, output, *, toast_guid=None, toast_host=None,
                    mode="pickup", comparison_days=()):
    """Record a single check on an already verified browser page."""
    _options(provider, mode, toast_guid, toast_host)
    _comparison_days(provider, day, comparison_days)
    settings = {"mode": mode} if mode == "delivery" else {}
    if comparison_days:
        settings["comparison_days"] = tuple(comparison_days)
    output.mkdir(parents=True, exist_ok=False)
    evidence = adapter(provider).capture(page, url, store_id, day, **settings)
    receipt = {
        "schema_version": SCHEMA, "provider": provider, "mode": mode,
        "url": url, "store_id": store_id, "day": day.isoformat(),
        "observed_at": datetime.now(LOCAL).isoformat(), "timezone": LOCAL.key,
        "evidence": evidence,
    }
    if toast_guid is not None:
        receipt["toast_guid"] = toast_guid
    if toast_host is not None:
        receipt["toast_host"] = toast_host
    if comparison_days:
        receipt["comparison_days"] = [str(d) for d in comparison_days]
    _evaluate(receipt)
    with (output / "receipt.json").open("x", encoding="utf-8") as stream:
        json.dump(receipt, stream, indent=2, ensure_ascii=False, allow_nan=False)
        stream.write("\n")
    # A screenshot is supporting evidence. A screenshot timeout cannot change the result.
    from playwright.sync_api import Error as PlaywrightError
    try:
        page.screenshot(path=output / "final.png", timeout=8000)
    except PlaywrightError:
        print("Saved receipt without final screenshot", file=sys.stderr)
    return receipt


def _summary(receipt):
    keys = ("provider", "store_id", "mode", "day", "observed_at", "result", "comparisons")
    return {k: receipt[k] for k in keys if k in receipt}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    live = actions.add_parser("check", help="Visit a single storefront through a verified datacenter proxy")
    live.add_argument("provider", choices=PROVIDERS)
    live.add_argument("day", type=date.fromisoformat, metavar="YYYY-MM-DD")
    live.add_argument("url", help="Storefront URL")
    live.add_argument("--store-id", help="Optional expected listing ID or Clover slug")
    live.add_argument("--mode", choices=("pickup", "delivery"), default="pickup",
                      help="Delivery is a separate DoorDash-only observation")
    live.add_argument("--compare-day", type=date.fromisoformat, action="append", default=[],
                      help="Additional date from the same DoorDash or Toast calendar (repeatable)")
    live.add_argument("--compare-layout", action="store_true",
                      help="Try an isolated narrow view only for unexplained missing pickup controls")
    live.add_argument("--retry-from", type=Path, action="append", default=[],
                      help="Restrict Toast to an eligible service window. Supply each prior check")
    live.add_argument("--route", required=True, help="Configured static datacenter route")
    live.add_argument("--out", type=Path, required=True, help="New directory for the receipt and screenshot")
    offline = actions.add_parser("replay", help="Re-evaluate one saved receipt offline")
    offline.add_argument("receipt", type=Path)
    for action in (live, offline):
        action.add_argument("--toast-guid", help="Expected Toast restaurant GUID from the branch registry")
        action.add_argument("--toast-host", help="Independently known merchant hostname for a custom redirect")
    args = parser.parse_args(argv)
    try:
        if args.action == "check":
            receipt = check(args.provider, args.day, args.url, route=args.route,
                            output=args.out, store_id=args.store_id, toast_guid=args.toast_guid,
                            toast_host=args.toast_host, mode=args.mode, comparison_days=args.compare_day,
                            compare_layout=args.compare_layout, retry_from=args.retry_from)
        else:
            receipt = json.loads(args.receipt.read_text(encoding="utf-8"))
            _evaluate(receipt, toast_guid=args.toast_guid, toast_host=args.toast_host)
    except (KeyError, ValueError, TypeError, RuntimeError, OSError) as error:
        parser.error(str(error))
    summary = _summary(receipt)
    if args.action == "check" and "narrow" in receipt:
        summary["narrow"] = receipt["narrow"]
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
