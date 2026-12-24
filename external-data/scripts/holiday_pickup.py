"""Compare dated Uber Eats pickup calendars. Offline unless --refresh-into is explicit."""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from menu_browser_interactions import page_challenge_signal
from pickup_lookahead import verified_page
from pickup_navigation import goto_storefront
from ubereats_pickup_ui import check_picker, date_label, option_label
from ubereats_capture import (
    BOOTSTRAP_JS, MODE_STATE_JS, CaptureReadError, bootstrap_context, post_read,
    save_json, store_id_from_url,
)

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
    reason: str = ""
    current_message: str = ""
    picker_status: str | None = None
    pending_starts: int = 0


def _matches_label(view, start):
    text = (view.get("text") or {}).get("accessibilityText")
    if not isinstance(text, str):
        return False
    match = re.fullmatch(r"(1[0-2]|[1-9]):([0-5]\d)\s*([AP]M)\s*[–-]\s*\d{1,2}:\d\d\s*[AP]M", text)
    if not match:
        return False
    hour, minute, period = match.groups()
    return ((int(hour) % 12) + (12 if period == "PM" else 0)) * 60 + int(minute) == start


def pickup_slots(data, day):
    """Use the pickup picker, never recurring hours, delivery ranges or a group deadline."""
    picker = data.get("timeWindowPicker") or {}
    header = (picker.get("headerText") or {}).get("accessibilityText")
    if header != "Schedule pickup" or (data.get("scheduledOrderInfo") or {}).get("isSchedulable") is not True:
        return "unknown", [], False
    dates = [row for row in picker.get("dates") or [] if row.get("date") == day.isoformat()]
    if len(dates) != 1:
        return "unknown", [], False
    row = dates[0]
    if row.get("viewState") == "DISABLED" and row.get("listItems") == []:
        return "disabled", [], False
    if row.get("viewState") != "PRIMARY":
        return "unknown", [], False
    return _pickup_starts(row, day)


def _pickup_starts(row, day):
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
            # Some sessions shift all timestamps one or two hours ahead. Preserve
            # a late displayed start only when the label confirms the minute on
            # this picker date. Never move a slot to the following day's list.
            if local.date() != day:
                delta = (local.date() - day).days * 1440 + local.hour * 60 + local.minute - start
                if delta not in (60, 120) or not _matches_label(view, start):
                    continue
        starts.add(start)
    if not starts:
        return "unknown", [], conflict
    return "offered", sorted(starts), conflict


def pickup_signal(data, day):
    signal, starts, conflict = pickup_slots(data, day)
    return signal, None if signal == "unknown" else len(starts), conflict


def _verified_data(doc):
    req, response = doc["request_body"], doc["response"]
    body = response["body"]
    data = body["data"]
    uid = data["uuid"]
    if (doc["endpoint"] != "getStoreV1" or response["http_status"] != 200
            or body["status"] != "success" or not uid or req["storeUuid"] != uid
            or req["diningMode"] != "PICKUP" or req["time"] != {"asap": True}):
        raise ValueError("Not a matching pickup calendar receipt")
    url = doc.get("source_url", "")
    if url and store_id_from_url(url) != uid:
        raise ValueError("Store URL mismatch")
    return data


def _pending_options(data, day):
    """Find only labeled options for a pickup day with an unset flag, never a refusal."""
    if (data.get("scheduledOrderInfo") or {}).get("isSchedulable") is not None:
        return {}
    picker = data.get("timeWindowPicker") or {}
    if (picker.get("headerText") or {}).get("accessibilityText") != "Schedule pickup":
        return {}
    rows = [r for r in picker.get("dates") or [] if r.get("date") == day.isoformat()]
    if len(rows) != 1 or rows[0].get("viewState") != "PRIMARY":
        return {}
    row = rows[0]
    if (row.get("secondaryText") or {}).get("accessibilityText") != date_label(day):
        return {}
    options = {}
    for item in row.get("listItems") or []:
        view = item.get("timeWindowViewModel") or {}
        window = view.get("timeWindow") or {}
        label = (view.get("text") or {}).get("accessibilityText")
        start = window.get("startTime")
        if (not _matches_label(view, start)
                or not _pickup_starts({"listItems": [item]}, day)[1]):
            continue
        options[option_label(label)] = start
    return options


def _verified_view(proof, uid, day):
    return (proof.get("ready") is True and proof.get("dismissed") is True
            and proof.get("mode") == "PICKUP" and proof.get("store_id") == uid
            and proof.get("day") == day.isoformat() and proof.get("timezone") == LOCAL.key)


def inspect_calendar(doc, day):
    """Replay the original pickup receipt, including any independently observed UI proof."""
    data = _verified_data(doc)
    signal, starts, conflict = pickup_slots(data, day)
    picker = data.get("timeWindowPicker") or {}
    proof = doc.get("picker_validation") or {}
    current = doc.get("ordering_banner") or data.get("closedMessage") or proof.get("restriction") or ""
    options = {}
    if signal != "unknown":
        reason = "pickup_picker" if starts else "disabled_in_picker"
    elif current:
        reason = "current_outage"
    elif not picker:
        reason = "missing_picker"
    elif (picker.get("headerText") or {}).get("accessibilityText") != "Schedule pickup":
        reason = "wrong_picker"
    elif (data.get("scheduledOrderInfo") or {}).get("isSchedulable") is False:
        reason = "scheduling_disabled"
    elif not any(r.get("date") == day.isoformat() for r in picker.get("dates") or []):
        reason = "date_missing"
    elif options := _pending_options(data, day):
        reason = "scheduling_flag_unset"
        # One actionable option verifies only that option. Never promote every
        # nominal time in the payload, or reuse a proof from a comparison date.
        label = proof.get("option")
        if (proof.get("status") == "actionable" and _verified_view(proof, data["uuid"], day)
                and proof.get("date_label") == date_label(day) and label in options):
            signal, starts, reason = "offered", [options[label]], "verified_picker"
            row = next(r for r in picker["dates"] if r["date"] == day.isoformat())
            conflict = _pickup_starts(row, day)[2]
    else:
        reason = "unverified_date"
    return dict(signal=signal, reason=reason, starts=["%02d:%02d" % divmod(v, 60) for v in starts],
                clock_conflict=conflict, current_message=current, picker_status=proof.get("status"),
                pending_starts=len(set(options.values())) if signal == "unknown" else 0)


def missing_controls(doc, day):
    result = inspect_calendar(doc, day)
    proof = doc.get("picker_validation") or {}
    return (not doc.get("navigation_wait") and result["reason"] == "scheduling_flag_unset"
            and _verified_view(proof, doc["request_body"]["storeUuid"], day)
            and proof.get("status") in {"missing_opener", "missing_date", "missing_option"})


def read_receipt(path, day):
    doc = json.loads(path.read_text())
    result = inspect_calendar(doc, day)
    data = doc["response"]["body"]["data"]
    if doc.get("observed_at"):
        instant = datetime.fromisoformat(doc["observed_at"])
        if instant.tzinfo is None:
            raise ValueError(f"Missing UTC offset: {path}")
    else:
        # Existing harvests use the start of the capture as the directory name.
        instant = datetime.strptime(path.parent.name, "%Y%m%dT%H%M%S%fZ").replace(tzinfo=timezone.utc)
    count = None if result["signal"] == "unknown" else len(result["starts"])
    return Observation(data["uuid"], data["title"].strip(), data["location"]["address"],
                       instant.astimezone(LOCAL), result["signal"], count, result["clock_conflict"],
                       doc.get("source_url", ""), result["reason"], result["current_message"],
                       result["picker_status"], result["pending_starts"])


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
                     "checked_et", "signal", "distinct_starts", "clock_conflict", "source",
                     "reason", "current_message", "picker_status", "pending_starts"])
    counts = Counter()
    for uid, row in sorted(current.items(), key=lambda pair: pair[1].name.casefold()):
        before = previous.get(uid)
        if before and row.observed <= before.observed:
            raise ValueError(f"Recheck must be newer for {uid}")
        old = before.signal if before else ""
        counts[old, row.signal] += 1
        writer.writerow([day, uid, row.name, row.address, before.observed.isoformat() if before else "",
                         old, row.observed.isoformat(), row.signal, row.slots, row.clock_conflict, row.url,
                         row.reason, row.current_message, row.picker_status, row.pending_starts])
    for uid in previous.keys() - current.keys():
        counts[previous[uid].signal, "missing"] += 1
    return counts


# Reduce both sources inside the browser. Never transfer menus, customer
# coordinates or the rest of the React query cache into a pickup receipt.
CALENDAR_FIELDS = ("uuid", "title", "location", "hours", "timeWindowPicker",
                   "scheduledOrderInfo", "closedMessage")
CALENDAR_JS = """fields => {
    let queries;
    try {
        queries = """ + BOOTSTRAP_JS + """;
    } catch {
        return [];
    }
    return (queries || []).map(({queryKey: [name, req, ctx], data}) => ({
        queryKey: [name, {storeUuid:req?.storeUuid, diningMode:req?.diningMode,
                          time:req?.time, cbType:req?.cbType},
                         {diningMode:ctx?.diningMode, deliveryTime:ctx?.deliveryTime}],
        data: Object.fromEntries(fields.map(k => [k, data?.[k]]))
    }));
}"""


class BrowserRead:
    """Keep the existing read-only API fallback limited to scheduling fields."""

    @staticmethod
    def evaluate(page, expression):
        return page.evaluate("""async fields => {
            const result = await """ + expression + """;
            const data = result.body?.data;
            return {http_status: result.http_status, read_error: result.read_error,
                    body: {status: result.body?.status,
                           data: data && Object.fromEntries(fields.map(k => [k, data[k]]))}};
        }""", CALENDAR_FIELDS)


def _store_url(url, uid):
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.netloc != "www.ubereats.com"
            or store_id_from_url(url) != uid):
        raise ValueError("Store URL mismatch")
    return parts._replace(query="diningMode=PICKUP", fragment="").geturl()


def _embedded(queries, uid, day, *, verify_picker=False):
    """Accept exactly one matching, unscheduled pickup query for this day."""
    try:
        context = bootstrap_context(queries, uid, "pickup")
    except RuntimeError:
        return None
    request = context["request_body"]
    if request["time"] != {"asap": True}:
        return None
    data = next(q["data"] for q in queries if q["queryKey"] is context["query_key"])
    if not data.get("title") or not (data.get("location") or {}).get("address"):
        return None
    try:
        if pickup_signal(data, day)[0] == "unknown" and not (verify_picker and _pending_options(data, day)):
            return None
    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
        return None
    return request, data


def capture_calendar(page, url, uid, day, *, verify_picker=False):
    """Read one verified pickup storefront, with at most one supplementary read."""
    target = _store_url(url, uid)
    refusals = []

    def observe(response):
        if response.status in (403, 429) and (urlsplit(response.url).path.endswith("/getStoreV1")
                                              or response.request.is_navigation_request()):
            refusals.append(response.status)

    def check_page():
        if refusals:
            raise CaptureReadError("Store request refused", kind="http_error",
                                   http_status=429 if 429 in refusals else 403)
        _store_url(page.url, uid)
        title = page.title()
        if (page_challenge_signal(page.url, title)
                or any(text in title.lower() for text in ("captcha", "too many requests", "are you a robot"))):
            raise CaptureReadError("Store access interrupted", kind="challenge")
        mode = page.evaluate(MODE_STATE_JS)
        if ((mode["selected"] and mode["selected"] != ["PICKUP"])
                or (mode["offered"] and "PICKUP" not in mode["offered"])):
            raise CaptureReadError("Pickup mode unavailable", kind="wrong_mode")
        return mode

    page.on("response", observe)
    try:
        navigation = {}
        response = goto_storefront(page, target, timeout=35000, evidence=navigation)
        if not response or response.status != 200:
            raise CaptureReadError("Store landing page not verified", kind="landing_failed",
                                   http_status=response.status if response else None)
        page.wait_for_timeout(2800)
        mode = check_page()
        embedded = _embedded(page.evaluate(CALENDAR_JS, CALENDAR_FIELDS), uid, day,
                             verify_picker=verify_picker)
        _store_url(page.url, uid)
        if embedded:
            request, data = embedded
            # Normalize to the existing receipt shape. HTTP status here is the
            # storefront document's status, not a second API transaction.
            doc = {
                "calendar_source": "storefront", "endpoint": "getStoreV1",
                "request_body": request,
                "response": {"http_status": response.status, "body": {"status": "success", "data": data}},
            }
        else:
            mode = check_page()
            doc = post_read(BrowserRead(), page, "getStoreV1", {
                "storeUuid": uid, "diningMode": "PICKUP", "time": {"asap": True},
                "cbType": "EATER_ENDORSED",
            })
            _store_url(page.url, uid)
            data = doc["response"]["body"]["data"]
            if data.get("uuid") != uid:
                raise CaptureReadError("Unexpected store", kind="wrong_store")
            doc["calendar_source"] = "api"
        doc.update(navigation)
        if mode.get("ordering_banner"):
            doc["ordering_banner"] = mode["ordering_banner"]
        if verify_picker and inspect_calendar(doc, day)["reason"] == "scheduling_flag_unset":
            doc["picker_validation"] = check_picker(page, uid, day, _pending_options(data, day), check_page)
        return doc
    finally:
        page.remove_listener("response", observe)


def refresh(observations, route, dest, day, *, verify_picker=False, compare_layout=False):
    if not observations:
        raise ValueError("Supply at least one saved store to refresh")
    if compare_layout and (not verify_picker or len(observations) != 1):
        raise ValueError("Layout comparison requires one store and --verify-picker")
    for uid, row in observations.items():
        _store_url(row.url, uid)

    def visit(folder, **profile):
        folder.mkdir(parents=True, exist_ok=False)
        with verified_page(route, **profile) as page:
            for uid, row in observations.items():
                doc = capture_calendar(page, row.url, uid, day, verify_picker=verify_picker)
                doc.update(source_url=row.url, observed_at=datetime.now(timezone.utc).isoformat())
                if profile:
                    doc["viewport"] = list(profile["viewport"])
                save_json(folder / f"{uid}.ue.json", doc)
            return doc

    if not compare_layout:
        visit(dest)
    elif missing_controls(visit(dest, viewport=(1280, 800)), day):
        visit(dest / "narrow", viewport=(415, 835))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day", type=date.fromisoformat)
    parser.add_argument("receipts", nargs="+", type=Path, help="Saved pickup getStoreV1 JSON files")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--compare-with", type=Path, help="Newer directory of *.ue.json snapshots")
    mode.add_argument("--refresh-into", type=Path, help="Live recheck into a new directory")
    parser.add_argument("--route", help="Configured static datacenter route for the live recheck")
    parser.add_argument("--verify-picker", action="store_true",
                        help="Check a pickup time without selecting it when the scheduling flag is unset")
    parser.add_argument("--compare-layout", action="store_true",
                        help="Retry missing picker controls once at mobile width for one store")
    args = parser.parse_args()
    if bool(args.route) != bool(args.refresh_into):
        parser.error("--route and --refresh-into must be supplied together")
    if args.verify_picker and not args.refresh_into:
        parser.error("--verify-picker requires --refresh-into and --route")
    if args.compare_layout and not args.verify_picker:
        parser.error("--compare-layout requires --verify-picker")
    baseline = load(args.receipts, args.day)
    if args.compare_layout and len(baseline) != 1:
        parser.error("--compare-layout requires a single store")
    if args.refresh_into:
        refresh(baseline, args.route, args.refresh_into, args.day,
                verify_picker=args.verify_picker, compare_layout=args.compare_layout)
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
