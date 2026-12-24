"""Read a single DoorDash store's pickup calendar without harvesting its menu."""
from __future__ import annotations

import json
import re
from datetime import date, datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

LOCAL = ZoneInfo("America/Detroit")
ORIGIN = "https://www.doordash.com"
STORE_PATH = re.compile(
    r"/(?:en-US/)?(?:convenience/)?store/(?:[^/\\]+-)?([1-9][0-9]*)(?:/[0-9]+)?/?"
)
SCHEDULE = ORIGIN + "/unified-gateway/schedule/v1/schedule_availability"


def store_id_from_url(url: str) -> str:
    parts = urlsplit(url)
    match = STORE_PATH.fullmatch(parts.path)
    if (parts.scheme != "https" or parts.netloc.lower() not in {"doordash.com", "www.doordash.com"}
            or not match):
        raise ValueError("Expected a DoorDash store URL with a numeric listing ID")
    return match[1]


def _calendar_url(store_id):
    # The schedule picker can request DELIVERY even with the pickup radio checked.
    # Keep its empty menu filter and ASAP estimate, but bind the request to pickup.
    return (f"{SCHEDULE}?store_id={store_id}&menu_id=&asap_minutes_estimate=30"
            "&fulfillment_type=PICKUP")


_PICKUP_READY = """() => {
    if (/just a moment|access denied|verify you are human|captcha/i.test(document.title)
        || document.querySelector('iframe[src*="challenges.cloudflare.com"], #challenge-form'))
        return 'challenge';
    if (document.querySelector('[data-testid="MenuOrderMethodToggleDelivery"][aria-checked="true"]'))
        return false;
    if (document.querySelector('[data-testid="MenuOrderMethodTogglePickup"][aria-checked="true"]'))
        return 'pickup';
    return false;
}"""

_SCHEDULE_READ = """async ({store, url}) => {
    if (location.href !== store) return {error: 'store_changed'};
    const response = await fetch(url, {
        mode: 'same-origin', credentials: 'same-origin', redirect: 'error',
        signal: AbortSignal.timeout(12000)
    });
    if (response.url !== url) return {error: 'unexpected_calendar_url'};
    if (response.status !== 200 || !response.headers.get('content-type')?.includes('application/json'))
        return {error: 'calendar_unavailable', status: response.status};
    const body = await response.json();
    return {schedule_url: response.url, status: response.status, available_days: body.available_days};
}"""


def _stamp(row):
    value = row["day_timestamp"]
    if any(type(value[key]) is not int for key in ("year", "month", "day")):
        raise ValueError("Invalid calendar date")
    return date(value["year"], value["month"], value["day"])


def _asap(item):
    # Open stores prepend a relative estimate such as "30 min" to today's slots.
    return item["range_min"] is None and item["range_max"] is None


def _selectable(item):
    disabled = item.get("is_disabled")
    if disabled is not None and type(disabled) is not bool:
        raise ValueError("Invalid pickup status")
    return not disabled and not _asap(item)


def _compact(days, target):
    """Keep all target intervals and one supporting interval per other date."""
    if not isinstance(days, list):
        raise ValueError("Missing calendar")
    result = []
    for row in days:
        stamp = _stamp(row)
        windows = row["time_windows"]
        if not isinstance(windows, list):
            raise ValueError("Invalid pickup windows")
        if stamp != target:
            windows = [item for item in windows if _selectable(item)][:1]
        fields = ("display_string", "range_min", "range_max", "is_disabled")
        result.append({
            "day_timestamp": {"year": stamp.year, "month": stamp.month, "day": stamp.day},
            "is_disabled": row["is_disabled"],
            "time_windows": [{k: item[k] for k in fields if k in item} for item in windows],
        })
    return result


def capture(page, url: str, store_id: str, day: date) -> dict:
    """Use a public storefront's anonymous browser session for one calendar read."""
    from playwright.sync_api import Error as PlaywrightError

    if store_id_from_url(url) != store_id:
        raise ValueError("DoorDash store ID mismatch")
    evidence = {"day": day.isoformat()}
    try:
        prefix = "/convenience" if "/convenience/store/" in urlsplit(url).path else ""
        response = page.goto(f"{ORIGIN}{prefix}/store/{store_id}/?pickup=true",
                             wait_until="domcontentloaded", timeout=36000)
        if not response or not response.ok:
            return {**evidence, "error": "store_unavailable"}
        ready = page.wait_for_function(_PICKUP_READY, timeout=12000).json_value()
        if ready != "pickup":
            return {**evidence, "error": "challenge"}
        resolved = page.url
        if store_id_from_url(resolved) != store_id or not resolved.startswith(ORIGIN + "/"):
            return {**evidence, "error": "store_mismatch"}
        evidence.update(store_url=resolved.split("?")[0].split("#")[0], pickup_selected=True)
        calendar = page.evaluate(_SCHEDULE_READ, {"store": resolved, "url": _calendar_url(store_id)})
        if "error" in calendar:
            return {**evidence, **calendar}
        calendar["available_days"] = _compact(calendar["available_days"], day)
        return {**evidence, **calendar}
    except PlaywrightError:
        return {**evidence, "error": "calendar_unavailable" if "store_url" in evidence
                else "pickup_ui_unavailable"}
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return {**evidence, "error": "invalid_store_or_calendar"}


def schedule_expression(page_url: str, store_id: str) -> str:
    """JavaScript that reads this store's pickup calendar inside its open page."""
    return f"({_SCHEDULE_READ})({json.dumps({'store': page_url, 'url': _calendar_url(store_id)})})"


def pickup_slots(calendar: dict) -> dict[date, list[tuple[datetime, datetime]]]:
    """Every dated pickup slot in a full calendar response, in Detroit time."""
    if calendar.get("error") or not isinstance(calendar.get("available_days"), list):
        raise ValueError(f"Pickup calendar unavailable: {calendar.get('error') or 'no days'}")
    slots = {}
    for row in calendar["available_days"]:
        day = _stamp(row)
        periods = [] if row.get("is_disabled") else [
            _period(item, day) for item in row["time_windows"] if _selectable(item)]
        if periods:
            slots[day] = sorted(periods)
    if not slots:
        raise ValueError("Pickup calendar offers no times")
    return slots


def _local_time(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None or stamp.second or stamp.microsecond:
        raise ValueError("Invalid pickup time")
    return stamp.astimezone(LOCAL)


def _period(item, day):
    start, end = _local_time(item["range_min"]), _local_time(item["range_max"])
    label = "-".join(t.strftime("%I:%M %p").lstrip("0") for t in (start, end))
    if (start.date() != day or not start < end or (end.date() - day).days > 1
            or label != item["display_string"]):
        raise ValueError("Inconsistent local pickup interval")
    return start, end


def _ranges(periods, day):
    merged = []
    for start, end in sorted(periods):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return [{"start": start.strftime("%H:%M"), "end": end.strftime("%H:%M"),
             "end_day_offset": (end.date() - day).days} for start, end in merged]


def _empty(reason, signal="unknown"):
    return {"signal": signal, "reason": reason, "starts": [], "windows": []}


def interpret(evidence: dict, store_id: str, day: date) -> dict:
    """Recheck the storefront, pickup request and dated intervals on every replay."""
    try:
        if evidence["day"] != day.isoformat():
            return _empty("date_mismatch")
        if isinstance(evidence.get("error"), str) and evidence["error"]:
            return _empty(evidence["error"])
        if store_id_from_url(evidence["store_url"]) != store_id:
            return _empty("store_mismatch")
        if (evidence["pickup_selected"] is not True or evidence["status"] != 200
                or evidence["schedule_url"] != _calendar_url(store_id)):
            return _empty("unverified_pickup_calendar")
        calendar = {}
        target_disabled = False
        for row in evidence["available_days"]:
            stamp, disabled, windows = _stamp(row), row["is_disabled"], row["time_windows"]
            if (stamp in calendar or not isinstance(windows, list)
                    or (disabled is not None and type(disabled) is not bool)):
                return _empty("invalid_calendar")
            periods = [_period(item, stamp) for item in windows if _selectable(item)]
            if periods and disabled:
                return _empty("conflicting_pickup_status")
            if stamp == day:
                target_disabled = disabled
            calendar[stamp] = periods
        if target_disabled:
            return _empty("pickup_day_disabled", "disabled")
        if day not in calendar:
            offered = [stamp for stamp, periods in calendar.items() if periods]
            if offered and min(offered) < day < max(offered):
                return _empty("gap_in_pickup_calendar", "not_listed")
            return _empty("outside_pickup_horizon" if offered else "empty_calendar")
        if not calendar[day]:
            return _empty("no_verified_times")
        return {"signal": "offered", "reason": "pickup_windows",
                "starts": sorted({start.strftime("%H:%M") for start, _ in calendar[day]}),
                "windows": _ranges(calendar[day], day)}
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return _empty("invalid_calendar")
