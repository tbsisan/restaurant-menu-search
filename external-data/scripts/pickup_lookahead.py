"""Inspect one branch's pickup availability for one Detroit date, or replay a saved check."""
from __future__ import annotations

import argparse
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
def verified_page(route):
    proxy, meta = resolve_datacenter_proxy(route)
    if meta["proxy_kind"] not in {"static", "datacenter"}:
        raise ValueError("A static datacenter route is required")
    expected = ipaddress.ip_address(urlsplit(proxy["server"]).hostname)
    from camoucat.sync_api import Camoucat

    with Camoucat(headless=True, humanize=True, os="windows", proxy=proxy, geoip=True) as browser:
        page = browser.new_page(locale="en-US", timezone_id=LOCAL.key,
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


def interpret(receipt):
    """Always derive the answer from the evidence, including on replay."""
    if (receipt["schema_version"] != SCHEMA or receipt["mode"] != "pickup"
            or receipt["timezone"] != LOCAL.key):
        raise ValueError("Unsupported pickup receipt")
    provider, store_id = receipt["provider"], receipt["store_id"]
    if not store_id:
        raise ValueError("Missing store ID")
    branch(provider, receipt["url"], store_id)
    day = date.fromisoformat(receipt["day"])
    observed = datetime.fromisoformat(receipt["observed_at"])
    if observed.tzinfo is None or observed.astimezone(LOCAL).date() > day:
        raise ValueError("Receipt needs a dated observation on or before the requested day")
    result = adapter(provider).interpret(receipt["evidence"], store_id, day)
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


def check(provider, day, url, *, route, output, store_id=None):
    url, store_id = branch(provider, url, store_id)
    if day < datetime.now(LOCAL).date():
        raise ValueError("Use replay for past dates")
    if output.exists():
        raise FileExistsError(f"Choose a new output directory: {output}")
    with verified_page(route) as page:
        return capture_on_page(page, provider, day, url, store_id, output)


def capture_on_page(page, provider, day, url, store_id, output):
    """Record a single check on an already verified browser page."""
    output.mkdir(parents=True, exist_ok=False)
    evidence = adapter(provider).capture(page, url, store_id, day)
    receipt = {
        "schema_version": SCHEMA, "provider": provider, "mode": "pickup",
        "url": url, "store_id": store_id, "day": day.isoformat(),
        "observed_at": datetime.now(LOCAL).isoformat(), "timezone": LOCAL.key,
        "evidence": evidence,
    }
    receipt["result"] = interpret(receipt)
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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    live = actions.add_parser("check", help="Visit a single storefront through a verified datacenter proxy")
    live.add_argument("provider", choices=PROVIDERS)
    live.add_argument("day", type=date.fromisoformat, metavar="YYYY-MM-DD")
    live.add_argument("url", help="Storefront URL")
    live.add_argument("--store-id", help="Optional expected listing ID or Clover slug")
    live.add_argument("--route", required=True, help="Configured static datacenter route")
    live.add_argument("--out", type=Path, required=True, help="New directory for the receipt and screenshot")
    offline = actions.add_parser("replay", help="Re-evaluate one saved receipt offline")
    offline.add_argument("receipt", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.action == "check":
            receipt = check(args.provider, args.day, args.url, route=args.route,
                            output=args.out, store_id=args.store_id)
        else:
            receipt = json.loads(args.receipt.read_text(encoding="utf-8"))
            receipt["result"] = interpret(receipt)
    except (KeyError, ValueError, TypeError, RuntimeError, OSError) as error:
        parser.error(str(error))
    summary = {k: receipt[k] for k in ("provider", "store_id", "day", "observed_at", "result")}
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
