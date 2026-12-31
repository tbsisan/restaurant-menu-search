"""Read one DoorDash pickup or explicitly requested delivery calendar."""
from __future__ import annotations

import json
import re
from datetime import date, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from pickup_navigation import goto_storefront

LOCAL = ZoneInfo("America/Detroit")
ORIGIN = "https://www.doordash.com"
STORE_PATH = re.compile(
    r"/(?:en(?:-US)?/)?(?:convenience/)?store/(?:[^/\\]+-)?([1-9][0-9]*)(?:/[0-9]+)?/?"
)
SCHEDULE = ORIGIN + "/unified-gateway/schedule/v1/schedule_availability"


def store_id_from_url(url: str) -> str:
    parts = urlsplit(url)
    match = STORE_PATH.fullmatch(parts.path)
    if (parts.scheme != "https" or parts.netloc.lower() not in {"doordash.com", "www.doordash.com"}
            or not match):
        raise ValueError("Expected a DoorDash store URL with a numeric listing ID")
    return match[1]


def _calendar_url(store_id, mode="pickup"):
    # The schedule picker can request DELIVERY even with the pickup radio checked.
    # Keep its empty menu filter and ASAP estimate, but bind the request to the selected mode.
    if mode not in ("pickup", "delivery"):
        raise ValueError("Unknown DoorDash fulfillment mode")
    return (f"{SCHEDULE}?store_id={store_id}&menu_id=&asap_minutes_estimate=30"
            f"&fulfillment_type={mode.upper()}")


_READY = """() => {
    if (/just a moment|access denied|verify you are human|captcha/i.test(document.title)
        || document.querySelector('iframe[src*="challenges.cloudflare.com"], #challenge-form'))
        return 'challenge';
    const selected = document.querySelectorAll(
        '[data-testid="MenuOrderMethodToggle%(title)s"][aria-checked="true"], ' +
        '[data-testid="scheduling-container"] [role="button"][data-testid="%(mode)s-section"][aria-pressed="true"]'
    );
    return [...selected].some(e => e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden')
        ? '%(mode)s' : false;
}"""
_PICKUP_READY = _READY % {"title": "Pickup", "mode": "pickup"}
_DELIVERY_READY = _READY % {"title": "Delivery", "mode": "delivery"}
# Keep the scheduler and the menu reader on the same explicit listing notices.
_INACTIVE = re.compile(
    r"\bis not active[.!]?$|\bnot available on DoorDash right now\b|^this store isn['’]t available[.!]?$", re.I)
INACTIVE_PATTERN_JS = "new RegExp(" + json.dumps(_INACTIVE.pattern) + ", 'i')"
_STOREFRONT = Path(__file__).with_name("doordash_storefront_status.js").read_text(encoding="utf-8").replace(
    "__INACTIVE_PATTERN__", INACTIVE_PATTERN_JS)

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


def _compact(days, target, comparison_days=()):
    """Keep requested days in full and one supporting interval per other date."""
    if not isinstance(days, list):
        raise ValueError("Missing calendar")
    result = []
    for row in days:
        stamp = _stamp(row)
        windows = row["time_windows"]
        if not isinstance(windows, list):
            raise ValueError("Invalid pickup windows")
        if stamp != target and stamp not in comparison_days:
            windows = [item for item in windows if _selectable(item)][:1]
        fields = ("display_string", "range_min", "range_max", "is_disabled")
        result.append({
            "day_timestamp": {"year": stamp.year, "month": stamp.month, "day": stamp.day},
            "is_disabled": row["is_disabled"],
            "time_windows": [{k: item[k] for k in fields if k in item} for item in windows],
        })
    return result


_REOPENS = re.compile(r"\b(?:re)?opens?\s+(?:on\s+)?([a-z]{3,9})\.?\s+(\d{1,2})\b(?:,?\s+(\d{4}))?", re.I)
_UNAVAILABLE = re.compile(r"\b(?:unavailable|not accepting|temporarily closed|no longer available)\b", re.I)


def _reopens_on(view):
    """Use the local observation date, never the replay date, for a yearless banner."""
    for line in view.get("status", []):
        match = _REOPENS.search(line)
        if not match:
            continue
        try:
            observed = datetime.fromisoformat(view["observed_at"])
            if observed.tzinfo is None:
                return None
            today = observed.astimezone(LOCAL).date()
            name, number, year = match.groups()
            month = datetime.strptime(name, "%b" if len(name) == 3 else "%B").month
            year = int(year) if year else today.year + ((month, int(number)) < (today.month, today.day))
            return date(year, month, int(number)).isoformat()
        except (KeyError, ValueError, TypeError):
            continue
    return None


def _control_error(view, mode):
    if view.get("blocked"):
        return "challenge"
    if view.get("ready") is not True:
        return "storefront_not_ready"
    if any(_INACTIVE.search(line) for line in view.get("status", [])):
        return "inactive_listing"
    if view.get("offers_" + mode) is False:
        return mode + "_not_supported"
    if view.get("offers_scheduling") is False:
        return "scheduling_not_supported"
    if mode == "delivery" and "Enter address to see delivery time" in view.get("status", []):
        return "delivery_address_required"
    if view.get("mode") == mode:
        return None
    if _reopens_on(view):
        return "dated_reopening"
    if any(_UNAVAILABLE.search(s) for s in view.get("status", [])):
        return "ordering_unavailable"
    return "mode_mismatch" if view.get("mode") else mode + "_ui_unavailable"


def should_compare_layout(evidence):
    """Only compare profiles for a loaded store with unexplained missing controls."""
    mode = evidence.get("mode")
    view = evidence.get("storefront") or {}
    if (mode not in ("pickup", "delivery") or evidence.get("navigation_wait")
            or evidence.get("error") != mode + "_ui_unavailable"
            or _control_error(view, mode) != evidence["error"]):
        return False
    try:
        return store_id_from_url(evidence["store_url"]) == view["store_id"]
    except (KeyError, ValueError, TypeError):
        return False


def capture(page, url: str, store_id: str, day: date, *, mode: str = "pickup",
            comparison_days: tuple[date, ...] = (), pickup_timeout_ms: int = 12000) -> dict:
    """Use a public storefront's anonymous browser session for one calendar read."""
    from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeout

    if store_id_from_url(url) != store_id:
        raise ValueError("DoorDash store ID mismatch")
    schedule = _calendar_url(store_id, mode)
    evidence = {"day": day.isoformat(), "mode": mode}
    if comparison_days:
        evidence["comparison_days"] = sorted({d.isoformat() for d in comparison_days if d != day})
    try:
        prefix = "/convenience" if "/convenience/store/" in urlsplit(url).path else ""
        target = f"{ORIGIN}{prefix}/store/{store_id}/" + ("?pickup=true" if mode == "pickup" else "")
        response = goto_storefront(page, target, timeout=36000, evidence=evidence)
        if not response or not response.ok:
            return {**evidence, "error": "store_unavailable"}
        try:
            ready = _PICKUP_READY if mode == "pickup" else _DELIVERY_READY
            if page.wait_for_function(ready, timeout=pickup_timeout_ms).json_value() == "challenge":
                return {**evidence, "error": "challenge"}
        except PlaywrightTimeout:
            # Single-mode and convenience pages may lack the standard radio group.
            pass
        resolved = page.url
        if store_id_from_url(resolved) != store_id or not resolved.startswith(ORIGIN + "/"):
            return {**evidence, "error": "store_mismatch"}
        evidence["store_url"] = resolved.split("?")[0].split("#")[0]
        view = page.evaluate(_STOREFRONT, store_id)
        view["observed_at"] = datetime.now(LOCAL).isoformat()
        evidence["storefront"] = view
        if page.url != resolved or view.get("store_id") != store_id:
            return {**evidence, "error": "store_mismatch"}
        error = _control_error(view, mode)
        if error:
            return {**evidence, "error": error}
        evidence[mode + "_selected"] = True
        calendar = page.evaluate(_SCHEDULE_READ, {"store": resolved, "url": schedule})
        if "error" in calendar:
            return {**evidence, **calendar}
        calendar["available_days"] = _compact(calendar["available_days"], day, comparison_days)
        return {**evidence, **calendar}
    except PlaywrightError:
        return {**evidence, "error": "calendar_unavailable" if evidence.get(mode + "_selected")
                else "storefront_not_ready"}
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return {**evidence, "error": "invalid_store_or_calendar"}


def schedule_expression(page_url: str, store_id: str) -> str:
    """JavaScript that reads this store's pickup calendar inside its open page."""
    return f"({_SCHEDULE_READ})({json.dumps({'store': page_url, 'url': _calendar_url(store_id)})})"


def capture_open_pickup(client, tab: str, store_id: str) -> dict:
    """Read all dates from the already verified shallow tab. No navigation or mode change."""
    if not client.route_verified or not (client.egress_evidence or {}).get("verified"):
        return {"error": "unverified_route"}
    # Keep the literal href for the in-page guard. The inventory URL strips a trailing slash.
    href = client.evaluate(tab, "location.href")
    if not href.startswith(ORIGIN + "/") or store_id_from_url(href) != store_id:
        return {"error": "store_mismatch"}
    view = client.evaluate(tab, f"({_STOREFRONT})({json.dumps(store_id)})")
    view["observed_at"] = datetime.now(LOCAL).isoformat()
    if view.get("store_id") != store_id:
        return {"error": "store_mismatch"}
    error = _control_error(view, "pickup")
    if error:
        return {"error": error}
    calendar = client.evaluate(tab, schedule_expression(href, store_id))
    if "error" in calendar:
        return calendar
    if client.evaluate(tab, "location.href") != href:
        return {"error": "store_changed"}
    days = calendar["available_days"]
    stamps = sorted(_stamp(row) for row in days)
    if not stamps:
        return {"error": "empty_calendar"}
    return dict(day=stamps[0].isoformat(), comparison_days=[d.isoformat() for d in stamps[1:]],
                mode="pickup", store_url=href.split("?")[0].split("#")[0], storefront=view,
                pickup_selected=True, status=calendar["status"], schedule_url=calendar["schedule_url"],
                available_days=_compact(days, stamps[0], stamps[1:]))


def pickup_slots(calendar: dict) -> dict[date, list[tuple[datetime, datetime]]]:
    """Every dated pickup slot in a full calendar response, in Detroit time."""
    if calendar.get("mode", "pickup") != "pickup" or calendar.get("delivery_selected"):
        raise ValueError("Expected a pickup calendar")
    if "schedule_url" in calendar:
        params = parse_qs(urlsplit(calendar["schedule_url"]).query, keep_blank_values=True)
        if params.get("fulfillment_type") != ["PICKUP"]:
            raise ValueError("Expected a pickup schedule URL")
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


def merge_windows(periods, day):
    """Merge touching local pickup intervals without filling breaks in service."""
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


def interpret(evidence: dict, store_id: str, day: date, *, mode: str = "pickup") -> dict:
    """Recheck the storefront, fulfillment mode and dated intervals on every replay."""
    if mode not in ("pickup", "delivery"):
        raise ValueError("Unknown DoorDash fulfillment mode")
    if evidence.get("mode", "pickup") != mode:
        return _empty("mode_mismatch")
    summary = {"mode": mode, "advisory": True} if mode == "delivery" else {}
    try:
        comparisons = evidence.get("comparison_days", [])
        if evidence["day"] != day.isoformat() and (
                not isinstance(comparisons, list) or day.isoformat() not in comparisons):
            return {**summary, **_empty("date_mismatch")}
        # Legacy pickup receipts have no mode field or diagnostic snapshot.
        view = evidence.get("storefront")
        if view is not None:
            if view["store_id"] != store_id or store_id_from_url(evidence["store_url"]) != store_id:
                return {**summary, **_empty("store_mismatch")}
            if opened := _reopens_on(view):
                summary["reopens_on"] = opened
            if view.get("status"):
                summary["storefront_status"] = view["status"]
        if isinstance(evidence.get("error"), str) and evidence["error"]:
            return {**summary, **_empty(evidence["error"])}
        if store_id_from_url(evidence["store_url"]) != store_id:
            return {**summary, **_empty("store_mismatch")}
        opposite = "pickup" if mode == "delivery" else "delivery"
        if (evidence.get(mode + "_selected") is not True or evidence.get(opposite + "_selected")
                or (("mode" in evidence or view is not None) and (not view or _control_error(view, mode)))
                or evidence["status"] != 200 or evidence["schedule_url"] != _calendar_url(store_id, mode)):
            return {**summary, **_empty(f"unverified_{mode}_calendar")}
        return {**summary, **_calendar_result(evidence["available_days"], day, mode)}
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return {**summary, **_empty("invalid_calendar")}


def _calendar_result(rows, day, mode):
    if not isinstance(rows, list):
        return _empty("invalid_calendar")
    calendar = {}
    target_disabled = False
    for row in rows:
        stamp, disabled, windows = _stamp(row), row["is_disabled"], row["time_windows"]
        if (stamp in calendar or not isinstance(windows, list)
                or (disabled is not None and type(disabled) is not bool)):
            return _empty("invalid_calendar")
        periods = [_period(item, stamp) for item in windows if _selectable(item)]
        if periods and disabled:
            return _empty(f"conflicting_{mode}_status")
        if stamp == day:
            target_disabled = disabled
        calendar[stamp] = periods
    if target_disabled:
        return _empty(f"{mode}_day_disabled", "disabled")
    if day not in calendar:
        offered = [stamp for stamp, periods in calendar.items() if periods]
        if not offered:
            return _empty("empty_calendar")
        if min(offered) < day < max(offered):
            return _empty(f"gap_in_{mode}_calendar", "not_listed")
        return {**_empty(f"outside_{mode}_horizon"), "first_available": min(offered).isoformat()}
    if not calendar[day]:
        return _empty("no_verified_times")
    return {"signal": "offered", "reason": f"{mode}_windows",
            "starts": sorted({start.strftime("%H:%M") for start, _ in calendar[day]}),
            "windows": merge_windows(calendar[day], day)}
