"""Read one Toast Online Ordering takeout calendar without selecting a time."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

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


# Only send the restaurant schedule and TAKE_OUT dates back to the reader.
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
  return {ROOT_QUERY: root};
}"""


def capture(page, url: str, store_id: str, day: date) -> dict:
    from playwright.sync_api import Error as PlaywrightError

    if store_id_from_url(url) != store_id:
        raise ValueError("Unexpected Toast store")
    evidence = {"store_id": store_id}
    try:
        response = page.goto(url + "?diningOption=takeout", wait_until="domcontentloaded", timeout=32000)
        page.wait_for_timeout(1600)
        evidence["resolved_url"] = page.url.split("?")[0].split("#")[0]
        if not response or not response.ok:
            return {**evidence, "error": "storefront_unavailable"}
        state = page.evaluate(CALENDAR_JS)
    except PlaywrightError:
        return {**evidence, "error": "storefront_unavailable"}
    try:
        restaurants = [v for v in state["ROOT_QUERY"].values() if isinstance(v, dict)]
        if len({v["guid"] for v in restaurants}) != 1:
            return {**evidence, "error": "ambiguous_or_missing_restaurant"}
        # The shared reader skips malformed periods. Never turn those into an
        # apparent zero-service holiday override.
        for upcoming in (restaurants[0].get("schedule") or {}).get("upcomingSchedules") or []:
            if upcoming["behavior"] != "TAKE_OUT":
                continue
            for row in upcoming["dailySchedules"]:
                if row["date"] == day.isoformat():
                    periods = row["servicePeriods"]
                    if not isinstance(periods, list) or any(
                            not (p["startTime"] and p["endTime"]) for p in periods):
                        return {**evidence, "error": "invalid_periods"}
        schedule = extract_ordering_state_schedule(state)
    except (KeyError, TypeError, AttributeError):
        return {**evidence, "error": "invalid_calendar"}
    for key in ("restaurant_guid", "timezone", "behavior", "daily_schedules", "future_schedule_dates"):
        evidence[key] = schedule[key]
    return evidence


def interpret(evidence: dict, store_id: str, day: date) -> dict:
    def unknown(reason):
        return {"signal": "unknown", "reason": reason, "starts": []}

    if evidence.get("error"):
        return unknown(evidence["error"])
    try:
        if (evidence["store_id"] != store_id or store_id_from_url(evidence["resolved_url"]) != store_id
                or not evidence["restaurant_guid"] or evidence["behavior"] != "TAKE_OUT"
                or evidence["timezone"] not in {"America/New_York", "America/Detroit"}):
            return unknown("unverified_takeout")
        zone = ZoneInfo(evidence["timezone"])
        schedules = [d for d in evidence["daily_schedules"] if d["date"] == day.isoformat()]
        if len(schedules) > 1:
            return unknown("duplicate_service_date")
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

    result = {"hours": hours, "override": override, "starts": sorted(starts)}
    if starts and schedules and not hours:
        return unknown("conflicting_closure_and_slots")
    if starts:
        return {**result, "signal": "offered", "reason": "dated_takeout_slots"}
    if schedules and override and not hours:
        return {**result, "signal": "disabled", "reason": "override_without_service"}
    if dates and min(dates) < day < max(dates) and day not in dates:
        return {**result, "signal": "not_listed", "reason": "gap_in_takeout_dates"}
    return {**result, "signal": "unknown", "reason": "hours_only" if hours else "no_dated_slots"}
