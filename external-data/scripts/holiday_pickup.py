"""Compare dated Uber Eats pickup calendars. Offline unless --refresh-into is explicit."""
from __future__ import annotations

import argparse
import csv
import ipaddress
import json
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from ubereats_capture import post_read, save_json, store_id_from_url

LOCAL = ZoneInfo("America/Detroit")


@dataclass(frozen=True)
class Observation:
    store_id: str
    name: str
    address: str
    observed: datetime
    signal: str
    slots: int | None
    clock_conflict: bool
    url: str


def pickup_signal(data, day):
    """Use the pickup picker, never recurring hours, delivery ranges or a group deadline."""
    picker = data.get("timeWindowPicker") or {}
    header = (picker.get("headerText") or {}).get("accessibilityText")
    if header != "Schedule pickup" or (data.get("scheduledOrderInfo") or {}).get("isSchedulable") is not True:
        return "unknown", None, False
    dates = [row for row in picker.get("dates") or [] if row.get("date") == day.isoformat()]
    if len(dates) != 1:
        return "unknown", None, False
    row = dates[0]
    if row.get("viewState") == "DISABLED" and row.get("listItems") == []:
        return "disabled", 0, False
    if row.get("viewState") != "PRIMARY":
        return "unknown", None, False

    starts = set()
    conflict = False
    for item in row.get("listItems") or []:
        view = item.get("timeWindowViewModel") or {}
        window = view.get("timeWindow") or {}
        start = window.get("startTime")
        if (view.get("viewState") != "PRIMARY" or window.get("date") != day.isoformat()
                or type(start) is not int or not 0 <= start < 1440):
            continue
        stamp = window.get("startTimeSeconds")
        if type(stamp) is int:
            local = datetime.fromtimestamp(stamp, LOCAL)
            if local.date() != day or local.hour * 60 + local.minute != start:
                conflict = True
            # Never count a Christmas Eve or Boxing Day instant as Christmas pickup.
            if local.date() != day:
                continue
        starts.add(start)
    if not starts:
        return "unknown", None, conflict
    return "offered", len(starts), conflict


def read_receipt(path, day):
    doc = json.loads(path.read_text())
    req, response = doc["request_body"], doc["response"]
    body = response["body"]
    data = body["data"]
    uid = data["uuid"]
    if (doc["endpoint"] != "getStoreV1" or response["http_status"] != 200
            or body["status"] != "success" or not uid or req["storeUuid"] != uid
            or req["diningMode"] != "PICKUP" or req["time"] != {"asap": True}):
        raise ValueError(f"Not a matching pickup calendar receipt: {path}")
    url = doc.get("source_url", "")
    if url and store_id_from_url(url) != uid:
        raise ValueError(f"Store URL mismatch: {path}")
    if doc.get("observed_at"):
        instant = datetime.fromisoformat(doc["observed_at"])
        if instant.tzinfo is None:
            raise ValueError(f"Missing UTC offset: {path}")
    else:
        # Existing harvests use the start of the capture as the directory name.
        instant = datetime.strptime(path.parent.name, "%Y%m%dT%H%M%S%fZ").replace(tzinfo=timezone.utc)
    return Observation(uid, data["title"].strip(), data["location"]["address"],
                       instant.astimezone(LOCAL), *pickup_signal(data, day), url)


def load(paths, day):
    observations = {}
    for path in paths:
        row = read_receipt(path, day)
        old = observations.get(row.store_id)
        if old and old.observed == row.observed and old != row:
            raise ValueError(f"Conflicting observations: {path}")
        if not old or old.observed < row.observed:
            observations[row.store_id] = row
    if not observations:
        raise ValueError("No pickup calendar receipts found")
    return observations


def report(previous, current, day, output):
    writer = csv.writer(output)
    writer.writerow(["day", "store_id", "restaurant", "address", "previous_et", "previous_signal",
                     "checked_et", "signal", "distinct_starts", "clock_conflict", "source"])
    counts = Counter()
    for uid, row in sorted(current.items(), key=lambda pair: pair[1].name.casefold()):
        before = previous.get(uid)
        if before and row.observed <= before.observed:
            raise ValueError(f"Recheck must be newer for {uid}")
        old = before.signal if before else ""
        counts[old, row.signal] += 1
        writer.writerow([day, uid, row.name, row.address, before.observed.isoformat() if before else "",
                         old, row.observed.isoformat(), row.signal, row.slots, row.clock_conflict, row.url])
    for uid in previous.keys() - current.keys():
        counts[previous[uid].signal, "missing"] += 1
    return counts


class BrowserRead:
    """Use the existing read-only Uber API adapter in a dedicated Camoucat page."""

    @staticmethod
    def evaluate(page, expression):
        return page.evaluate(expression)


def refresh(observations, route, dest):
    from camoucat.sync_api import Camoucat
    from marketplace_discovery.engine import resolve_datacenter_proxy

    proxy, meta = resolve_datacenter_proxy(route)
    if meta["proxy_kind"] not in {"static", "datacenter"}:
        raise ValueError("A static datacenter route is required")
    expected = ipaddress.ip_address(urlsplit(proxy["server"]).hostname)
    if any(urlsplit(row.url).scheme != "https" or urlsplit(row.url).netloc != "www.ubereats.com"
           for row in observations.values()):
        raise ValueError("Refresh requires verified store URLs on the saved snapshots")
    dest.mkdir(parents=True, exist_ok=False)
    with Camoucat(headless=True, humanize=True, os="windows", proxy=proxy, geoip=True) as browser:
        page = browser.new_page(locale="en-US", timezone_id=LOCAL.key)
        page.goto("https://api.ipify.org?format=json", timeout=18000)
        actual = json.loads(page.locator("body").inner_text())["ip"]
        if ipaddress.ip_address(actual) != expected:
            raise RuntimeError("Datacenter egress mismatch")
        first = next(iter(observations.values()))
        response = page.goto(first.url.split("?")[0] + "?diningMode=PICKUP",
                             wait_until="domcontentloaded", timeout=35000)
        if (not response or not response.ok or urlsplit(page.url).netloc != "www.ubereats.com"
                or store_id_from_url(page.url) != first.store_id):
            raise RuntimeError("Store landing page not verified")
        for uid, row in observations.items():
            page.wait_for_timeout(2800)
            doc = post_read(BrowserRead(), page, "getStoreV1", {
                "storeUuid": uid, "diningMode": "PICKUP", "time": {"asap": True},
                "cbType": "EATER_ENDORSED",
            })
            data = doc["response"]["body"]["data"]
            if data.get("uuid") != uid:
                raise RuntimeError(f"Unexpected store for {uid}")
            doc["response"]["body"]["data"] = {
                key: data.get(key) for key in ("uuid", "title", "location", "hours", "timeWindowPicker",
                                               "scheduledOrderInfo", "closedMessage")
            }
            doc.update(source_url=row.url, observed_at=datetime.now(timezone.utc).isoformat())
            save_json(dest / f"{uid}.ue.json", doc)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day", type=date.fromisoformat)
    parser.add_argument("receipts", nargs="+", type=Path, help="Saved pickup getStoreV1 JSON files")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--compare-with", type=Path, help="Newer directory of *.ue.json snapshots")
    mode.add_argument("--refresh-into", type=Path, help="Live recheck into a new directory")
    parser.add_argument("--route", help="Configured static datacenter route for the live recheck")
    args = parser.parse_args()
    if bool(args.route) != bool(args.refresh_into):
        parser.error("--route and --refresh-into must be supplied together")
    baseline = load(args.receipts, args.day)
    if args.refresh_into:
        refresh(baseline, args.route, args.refresh_into)
    later = args.refresh_into or args.compare_with
    if later:
        now = load(later.glob("*.ue.json"), args.day)
        counts = report(baseline, now, args.day, sys.stdout)
    else:
        counts = report({}, baseline, args.day, sys.stdout)
    for (old, new), count in sorted(counts.items()):
        print(f"{old or 'unpaired'} -> {new}  {count}", file=sys.stderr)


if __name__ == "__main__":
    main()
