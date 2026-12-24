"""Read one Toast Online Ordering takeout calendar without selecting a time."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, time, timedelta
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from pickup_navigation import goto_storefront
from toast_daypart import extract_ordering_state_schedule


def store_id_from_url(url: str) -> str:
    parts = urlsplit(url)
    host = parts.hostname or ""
    if host == "order.toasttab.com":
        match = re.fullmatch(r"/online/([a-zA-Z0-9_-]+)/?", parts.path)
    elif re.fullmatch(r"[a-z0-9-]+\.toast\.site", host):
        match = re.fullmatch(r"/order/([a-zA-Z0-9_-]+)/?", parts.path)
    else:
        match = None
    if not match or parts.scheme != "https" or parts.netloc.lower() != host:
        raise ValueError("Expected a Toast online ordering URL for one branch")
    return f"{host}/{match[1]}"


# Project takeout dates and visible ordering controls without returning the menu.
# The storefront may remove the global after hydration, so also read its JSON initializer.
CALENDAR_JS = r"""() => {
  let state = window.__OO_STATE__;
  if (!state?.ROOT_QUERY) {
    for (const script of document.scripts) {
      const text = script.textContent || '';
      const match = text.match(/^\s*window\.__OO_STATE__\s*=\s*/m);
      if (!match) continue;
      const json = text.slice(match.index + match[0].length);
      // More assignments can follow on the same script. Find the end
      // of the JSON object without evaluating the page's code.
      let depth = 0, quoted = false;
      for (let i = 0; i < json.length; i++) {
        const c = json[i];
        if (quoted && c === '\\') { i++; continue; }
        if (c === '"') quoted = !quoted;
        if (quoted) continue;
        if (c === '{') depth++;
        if (c === '}' && --depth === 0) {
          try { state = JSON.parse(json.slice(0, i + 1)); } catch {}
          break;
        }
      }
      break;
    }
  }
  const root = {};
  for (const [k, v] of Object.entries(state?.ROOT_QUERY || {})) {
    if (k.startsWith('restaurantV2(') || k.startsWith('restaurantV2ByShortUrl(')) {
      const r = v?.__ref ? state[v.__ref] : v;
      if (r?.__typename === 'Restaurant' && r.guid) {
        const {__typename, guid, timeZoneId, schedule} = r;
        root[k] = {__typename, guid, timeZoneId, schedule};
      }
    } else if (k.startsWith('diningOptions(') && Array.isArray(v)) {
      root[k] = v.filter(o => o?.behavior === 'TAKE_OUT')
                 .map(({behavior, futureSchedule}) => ({behavior, futureSchedule}));
    }
  }
  const visible = e => e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
  const button = id => [...document.querySelectorAll('button[data-testid="' + id + '"]')].find(visible);
  const timing = button('fulfillment-time-summary');
  const pickup = button('pickup-summary');
  const header = (document.body?.innerText || '').trim().slice(0, 850);
  const messages = header.split('\n').map(s => s.trim()).filter(s =>
    /not accepting|ordering .*(?:unavailable|not available)|\b(?:re)?opens?\b|ASAP only|closed|pickup only/i.test(s)
  ).map(s => s.slice(0, 151)).slice(0, 10);
  return {ROOT_QUERY: root, surface: {
    messages,
    timing_button: timing?.innerText?.trim().slice(0, 100) || null,
    timing_enabled: timing ? !timing.disabled && timing.getAttribute('aria-disabled') !== 'true' : null,
    pickup: pickup?.innerText?.trim().slice(0, 100) || null,
    blank: !header,
    loading: document.readyState === 'loading' || /^loading[.… ]*$/i.test(header),
    access_warning: /access denied|captcha|verify you are human|too many requests|just a moment|checking your browser/i
                    .test((document.title || '') + '\n' + header),
    viewport: [window.innerWidth, window.innerHeight]
  }};
}"""


def _ordering_ui(surface: dict) -> dict:
    """Keep the current ordering message independent of the target date's signal."""
    lines = surface["messages"]
    button = surface["timing_button"]
    banner = None
    if surface["access_warning"]:
        status = "access_warning"
    elif surface["loading"]:
        status = "loading"
    elif surface["blank"]:
        status = "blank"
    else:
        for status, pattern in (
            ("unavailable", r"ordering .*(?:unavailable|not available)"),
            ("not_accepting", r"not accepting"),
            ("asap_only", r"\bASAP only\b"),
            ("opens_later", r"\b(?:re)?opens\b"),
            ("closed_now", r"\bclosed\b"),
        ):
            banner = next((s for s in lines + [button or ""] if re.search(pattern, s, re.I)), None)
            if banner:
                break
        else:
            status = "missing_timing"
            if surface["timing_enabled"] is not None:
                status = "timing_available" if surface["timing_enabled"] else "timing_disabled"
    return {"status": status, "banner": banner, **surface}


def capture(page, url: str, store_id: str, day: date, *, comparison_days: tuple[date, ...] = ()) -> dict:
    from playwright.sync_api import Error as PlaywrightError

    if store_id_from_url(url) != store_id:
        raise ValueError("Unexpected Toast store")
    evidence = {"store_id": store_id, "requested_url": url.split("?")[0].split("#")[0]}
    if comparison_days:
        evidence["comparison_days"] = sorted({d.isoformat() for d in comparison_days if d != day})
    try:
        response = goto_storefront(page, evidence["requested_url"] + "?diningOption=takeout",
                                   timeout=32000, evidence=evidence)
        page.wait_for_timeout(1600)
        evidence["resolved_url"] = page.url.split("?")[0].split("#")[0]
        if not response or not response.ok:
            if (response and response.status in (403, 429)) or evidence.get("navigation_wait"):
                evidence["ui"] = {"status": "access_warning"}
            return {**evidence, "error": "storefront_unavailable"}
        # Never erase an unverified merchant routing parameter before replay.
        landing = urlsplit(page.url)
        if landing.query not in ("", "diningOption=takeout") or landing.fragment:
            return {**evidence, "error": "unverified_takeout"}
        state = page.evaluate(CALENDAR_JS)
    except PlaywrightError:
        return {**evidence, "error": "storefront_unavailable"}
    try:
        if "surface" in state:
            evidence["ui"] = _ordering_ui(state["surface"])
            if evidence["ui"]["status"] == "access_warning":
                return {**evidence, "error": "access_warning"}
        restaurants = [v for v in state["ROOT_QUERY"].values() if isinstance(v, dict)]
        if len({v["guid"] for v in restaurants}) != 1:
            return {**evidence, "error": "ambiguous_or_missing_restaurant"}
        # The shared reader skips malformed periods. Never turn those into an
        # apparent zero-service holiday override.
        invalid = set()
        for restaurant in restaurants:
            for upcoming in (restaurant.get("schedule") or {}).get("upcomingSchedules") or []:
                if upcoming["behavior"] != "TAKE_OUT":
                    continue
                for row in upcoming["dailySchedules"]:
                    periods = row.get("servicePeriods")
                    if not isinstance(periods, list) or any(
                            not isinstance(p, dict) or not p.get("startTime") or not p.get("endTime")
                            for p in periods):
                        invalid.add(row["date"])
                        row["servicePeriods"] = []  # Isolate this date from the shared parser.
        if invalid:
            evidence["invalid_service_dates"] = sorted(invalid)
        schedule = extract_ordering_state_schedule(state)
    except (KeyError, TypeError, AttributeError):
        return {**evidence, "error": "invalid_calendar"}
    for key in ("restaurant_guid", "timezone", "behavior", "daily_schedules", "future_schedule_dates"):
        evidence[key] = schedule[key]
    return evidence


def valid_guid(value) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value))


def valid_host(value) -> bool:
    """A canonical, bare DNS hostname supplied independently of the redirect."""
    return isinstance(value, str) and len(value) <= 253 and bool(re.fullmatch(
        r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", value
    ))


def _matches_storefront(resolved: str, store_id: str, expected_guid: str | None,
                        expected_host: str | None) -> bool:
    try:
        if store_id_from_url(resolved) == store_id:
            return True
    except ValueError:
        pass
    # Toast can redirect a shared ordering link to the merchant's own domain.
    # Only trust these routes with an independently supplied matching registry GUID.
    if not expected_guid or not re.fullmatch(r"order\.toasttab\.com/[\w-]+", store_id, re.ASCII):
        return False
    parts = urlsplit(resolved)
    host = parts.hostname or ""
    if (parts.scheme != "https" or parts.netloc.lower() != host or parts.query or parts.fragment
            or not valid_host(host) or resolved != parts.geturl()):
        return False
    hosted = bool(re.fullmatch(r"[a-z0-9-]+\.toast\.site", host))
    if host == "order.toasttab.com" or (not hosted and host != expected_host):
        return False
    slug = store_id.split("/", 1)[1]
    return parts.path in ("/order", "/order/", f"/order/{slug}", f"/order/{slug}/")


def interpret(evidence: dict, store_id: str, day: date, *, expected_guid: str | None = None,
              expected_host: str | None = None) -> dict:
    ui = {"ui": evidence["ui"]} if "ui" in evidence else {}

    def unknown(reason):
        return {"signal": "unknown", "reason": reason, "starts": [], **ui}

    if evidence.get("error"):
        return unknown(evidence["error"])
    try:
        if evidence.get("ui", {}).get("status") == "access_warning":
            return unknown("access_warning")
        if expected_host is not None and (not expected_guid or not valid_host(expected_host)):
            return unknown("unverified_takeout")
        if expected_guid is not None and (
                not valid_guid(expected_guid) or evidence["restaurant_guid"] != expected_guid):
            return unknown("restaurant_guid_mismatch")
        if (evidence["store_id"] != store_id
                or ("requested_url" in evidence and store_id_from_url(evidence["requested_url"]) != store_id)
                or not _matches_storefront(evidence["resolved_url"], store_id, expected_guid, expected_host)
                or not evidence["restaurant_guid"] or evidence["behavior"] != "TAKE_OUT"
                or evidence["timezone"] not in {"America/New_York", "America/Detroit"}):
            return unknown("unverified_takeout")
        if day.isoformat() in evidence.get("invalid_service_dates", ()):
            return unknown("invalid_periods")
        zone = ZoneInfo(evidence["timezone"])
        schedules = [d for d in evidence["daily_schedules"] if d["date"] == day.isoformat()]
        if len(schedules) > 1:
            return unknown("duplicate_service_date")
        if (not schedules and expected_host is not None
                and urlsplit(evidence["resolved_url"]).hostname == expected_host):
            return unknown("missing_service_date")
        hours, override = [], None
        if schedules:
            override = (schedules[0]["override_description"] or "").strip() or None
            for period in schedules[0]["service_periods"]:
                start, end = period["start_time"], period["end_time"]
                if start == end or not all(re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value)
                                           for value in (start, end)):
                    return unknown("ambiguous_hours")
                hours.append({"start": start, "end": end, "end_day_offset": int(end < start)})
        starts, dates = set(), set()
        for entry in evidence["future_schedule_dates"]:
            service_date = date.fromisoformat(entry["date"])
            if service_date in dates or not entry["times"]:
                return unknown("ambiguous_picker")
            dates.add(service_date)
            if service_date != day:
                continue
            # Toast can file the next morning under this business date. Exclude
            # those starts, and never promote last night's spillover to a full day.
            for raw in entry["times"]:
                slot = datetime.fromisoformat(raw)
                if slot.tzinfo is None or slot.second or slot.microsecond:
                    return unknown("invalid_slot")
                local = slot.astimezone(zone)
                if local.date() == day:
                    starts.add(local.strftime("%H:%M"))
                elif local.date() != day + timedelta(days=1):
                    return unknown("slot_date_mismatch")
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return unknown("invalid_calendar")

    result = {"hours": hours, "override": override, "starts": sorted(starts), **ui}
    if starts and schedules and not hours:
        return unknown("conflicting_closure_and_slots")
    if starts:
        return {**result, "signal": "offered", "reason": "dated_takeout_slots"}
    if schedules and override and not hours:
        return {**result, "signal": "disabled", "reason": "override_without_service"}
    if dates and min(dates) < day < max(dates) and day not in dates:
        return {**result, "signal": "not_listed", "reason": "gap_in_takeout_dates"}
    return {**result, "signal": "unknown", "reason": "hours_only" if hours else "no_dated_slots"}


def needs_profile_check(evidence: dict, store_id: str, day: date, *,
                        expected_guid: str | None = None, expected_host: str | None = None) -> bool:
    """A rendered pickup header lacks the expected control despite dated slots."""
    ui = evidence.get("ui") or {}
    if (not isinstance(ui, dict) or ui.get("status") != "missing_timing" or not ui.get("pickup")
            or not evidence.get("future_schedule_dates")):
        return False
    result = interpret(evidence, store_id, day, expected_guid=expected_guid, expected_host=expected_host)
    return result["reason"] in {"dated_takeout_slots", "hours_only", "no_dated_slots"}


def service_retry_eligible(evidence: dict, store_id: str, day: date, *,
                           now: datetime, previous_visits: Iterable[datetime],
                           expected_guid: str | None = None, expected_host: str | None = None) -> bool:
    """An hours-only target can be revisited once in a missed takeout service.

    Supply every prior observation for this listing, including the receipt being
    replayed. Any visit during a split service counts for its whole business date.
    An overnight period belongs to the date on which the period began.
    """
    previous = tuple(previous_visits or ())
    if not previous or any(not isinstance(t, datetime) or t.utcoffset() is None for t in (*previous, now)):
        return False
    if any(t >= now for t in previous):
        return False
    ui = evidence.get("ui") or {}
    if not isinstance(ui, dict) or ui.get("status") not in (None, "missing_timing", "timing_available", "opens_later"):
        return False
    trust = {"expected_guid": expected_guid, "expected_host": expected_host}
    if interpret(evidence, store_id, day, **trust)["reason"] != "hours_only":
        return False
    zone = ZoneInfo(evidence["timezone"])
    local = now.astimezone(zone)
    if local.date() > day:
        return False
    # A calendar may start the previous evening and run past midnight.
    for service_date in (local.date(), local.date() - timedelta(days=1)):
        periods = interpret(evidence, store_id, service_date, **trust).get("hours", [])
        windows = [
            (datetime.combine(service_date, time.fromisoformat(p["start"]), zone),
             datetime.combine(service_date + timedelta(days=p["end_day_offset"]),
                              time.fromisoformat(p["end"]), zone))
            for p in periods
        ]
        if any(start <= local < end for start, end in windows):
            return not any(start <= t.astimezone(zone) < end for t in previous for start, end in windows)
    return False
