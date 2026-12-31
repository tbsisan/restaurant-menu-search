"""Optional dated pickup evidence. Never select a time or infer service from weekly hours."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
import hashlib
import json
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

import doordash_pickup_lookahead as dd
import holiday_pickup as uber
import grubhub_pickup_lookahead as gh
from menu_capture_storage import atomic_json
import toast_app
import toast_pickup_lookahead as toast
from ubereats_harvest_state import read_artifact

LOCAL = ZoneInfo("America/Detroit")


def unknown(reason):
    return {"reason": reason, "days": {}}


def collect(provider, reader, *args):
    """Keep an optional parse or transport failure separate from the menu receipt."""
    try:
        result = reader(*args)
    except Exception as exc:
        # AccessStop and operator interrupts derive from SystemExit / BaseException.
        print(f"{provider} pickup calendar failed ({type(exc).__name__})", file=sys.stderr)
        result = unknown("calendar_read_failed")
    return dict(version=1, mode="pickup", timezone=LOCAL.key, **result)


def doordash(client, tab, store_id, workdir):
    evidence = dd.capture_open_pickup(client, tab, store_id)
    if "error" in evidence:
        status = evidence.get("status")
        if status in (401, 403, 429):
            event = "rate_limited" if status == 429 else "access_denied"
            return dict(unknown(event), http_status=status)
        return unknown(evidence["error"])
    path = workdir / "doordash.pickup-calendar.json"
    atomic_json(path, evidence)
    days = {key: dd.interpret(evidence, store_id, date.fromisoformat(key))
            for key in [evidence["day"], *evidence["comparison_days"]]}
    return dict(days=days, observed_at=evidence["storefront"]["observed_at"],
                evidence_file=path.name, evidence_sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def toast_calendar(target, doc):
    schedule = doc.get("hours")
    if not schedule:
        return unknown("missing_takeout_schedule")
    # Discovery links can omit the registry GUID. Shallow Toast verifies the
    # restaurant against both the first and last inventory before publication.
    observed = (doc.get("restaurant") or {}).get("restaurant_guid")
    guid = target.get("store_id") or observed
    if (not toast.valid_guid(guid) or observed not in (None, guid)
            or schedule.get("restaurant_guid") != guid):
        return unknown("unverified_restaurant_guid")
    url, final = doc["source_url"], doc["final_url"]
    slug = toast_app.order_slug(url)
    if slug:
        if toast_app.order_slug(final) != slug:
            return unknown("store_mismatch")
    elif toast.store_id_from_url(url) != toast.store_id_from_url(final):
        return unknown("store_mismatch")
    dates = {date.fromisoformat(row["date"]) for key in ("daily_schedules", "future_schedule_dates")
             for row in schedule[key]}
    if not dates:
        return unknown("missing_takeout_dates")
    return dict(days={day.isoformat(): toast.interpret_schedule(schedule, day) for day in sorted(dates)})


def _uber_day(receipt, picker_day):
    day = date.fromisoformat(picker_day["date"])
    result = uber.inspect_calendar(receipt, day)
    # Retain the picker clock as displayed. A conflicting timestamp is a warning,
    # never a reason to silently shift a slot into another day.
    offsets = set()
    unmatched_clock = False
    midnight = datetime.combine(day, time.min)
    periods = []
    starts = set(result["starts"])
    for item in picker_day.get("listItems") or []:
        view = item.get("timeWindowViewModel") or {}
        window = view.get("timeWindow") or {}
        stamp, minute = window.get("startTimeSeconds"), window.get("startTime")
        if (view.get("viewState") != "PRIMARY" or window.get("date") != day.isoformat()
                or type(minute) is not int or not 0 <= minute < 1440):
            continue
        start = midnight + timedelta(minutes=minute)
        if start.strftime("%H:%M") not in starts:
            continue
        end = window.get("endTime")
        if type(end) is int and minute < end < 2880:
            finish = midnight + timedelta(minutes=end)
            label = (view.get("text") or {}).get("accessibilityText") or ""
            expected = "-".join(t.strftime("%I:%M%p").lstrip("0") for t in (start, finish))
            if "".join(label.split()).replace("–", "-") == expected:
                periods.append((start, finish))
        if type(stamp) is int:
            local = datetime.fromtimestamp(stamp, LOCAL)
            delta = (local.date() - day).days * 1440 + local.hour * 60 + local.minute - minute
            if delta:
                offsets.add(delta)
                unmatched_clock |= not uber._matches_label(view, minute)
    if unmatched_clock and result["signal"] == "offered":
        result.update(signal="unknown", reason="unverified_picker_clock", starts=[])
        periods.clear()
    return {k: result[k] for k in ("signal", "reason", "starts", "clock_conflict", "pending_starts")} | {
        "clock_offsets_minutes": sorted(offsets), "windows": dd.merge_windows(periods, day)}


def uber_calendar(target, raw):
    menu = json.loads(raw.read_bytes())
    store = uber.store_id_from_url(target["url"])
    if (target.get("store_id") not in (None, store) or menu.get("order_mode") != "pickup"
            or menu.get("order_mode_verified") is not True or menu["restaurant"]["platform_restaurant_id"] != store):
        return unknown("unverified_pickup")
    request = menu["request_context"]["request_body"]
    if request["time"] != {"asap": True}:
        return unknown("scheduled_menu_context")
    # A fresh menu verification at the end of traversal may see changed availability.
    # Do not substitute an earlier offer for missing or disabled times in that receipt.
    end, = [ref for ref in menu["raw_artifacts"] if Path(ref["path"]).name == "store-end.json"]
    receipt = read_artifact(end)
    store_data = uber._verified_data(receipt)
    if store_data["uuid"] != store:
        return unknown("store_mismatch")
    if receipt["request_body"] != request:
        return unknown("request_context_mismatch")
    picker = store_data.get("timeWindowPicker") or {}
    if (picker.get("headerText") or {}).get("accessibilityText") != "Schedule pickup":
        return unknown("missing_pickup_picker")
    dates = picker.get("dates") or []
    if not dates:
        return unknown("missing_pickup_dates")
    return dict(days={row["date"]: _uber_day(receipt, row) for row in dates},
                evidence_file="store-end.json", evidence_sha256=end["sha256"])


def grubhub_calendar(target, raw):
    menu = json.loads(raw.read_bytes())
    store = gh.store_id_from_url(target["url"])
    notes = menu["extraction_notes"]
    context = notes["inventory_context"]
    if (target.get("store_id") not in (None, store) or menu.get("source") != "grubhub"
            or menu["restaurant"]["url"] != target["url"]
            or not store == context["header_restaurant_id"] == context["final_restaurant_id"]
            or context["proxy_egress_verified"] is not True or context["ui_verified"] is not True
            or notes["order_mode"] != "pickup" or context["selected_mode"] != "pickup"):
        return unknown("unverified_pickup")
    evidence = notes.get("pickup_observation")
    if not evidence:
        return unknown("no_pickup_observation")
    metadata = dict(observed_at=evidence.get("observed_at"), elapsed_s=evidence.get("elapsed_s"),
                    actions=evidence["actions"])
    status = evidence.get("source", {}).get("status")
    if status in (401, 403, 429):
        reason = "rate_limited" if status == 429 else "access_denied"
        return dict(unknown(reason), http_status=status, **metadata)
    if reason := evidence.get("error") or evidence.get("unavailable"):
        return dict(unknown(reason), **metadata)
    ui = evidence["calendar"]
    today = date.fromisoformat(ui["today"])
    horizon = ui.get("horizon")
    if type(horizon) is not int or horizon < 1:
        return dict(unknown("outside_verified_calendar"), **metadata)
    # Later disables today even for open restaurants. Only evaluate the
    # future dates within the picker's stated horizon, including gaps.
    days = {}
    for key in sorted(set(ui["disabled"]) | set(evidence["pickup_times"])):
        day = date.fromisoformat(key)
        if 1 <= (day - today).days <= horizon:
            days[key] = gh.interpret(dict(evidence, day=key), store, day)
    if not days:
        return dict(unknown("outside_verified_calendar"), **metadata)
    return dict(days=days, **metadata)


def from_menu(target, doc, raw):
    """Purely offline. Used both by new workers and for older audited inventories."""
    if (not doc.get("inventory_complete") or doc.get("scope") == "catalog_only"
            or doc.get("order_mode", "pickup") != "pickup" or not doc.get("order_mode_verified", True)):
        return unknown("unverified_pickup")
    if doc.get("source_url") != target["url"]:
        return unknown("store_mismatch")
    if target["provider"] == "grubhub":
        return grubhub_calendar(target, raw)
    if target["provider"] == "toast":
        return toast_calendar(target, doc)
    if target["provider"] == "ubereats":
        return uber_calendar(target, raw)
    return unknown("no_saved_calendar")
