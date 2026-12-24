"""Read Clover's pre-cart Ordering availability dialog and replay its evidence.

Clover can generate these choices from ordinary weekly hours and lead time.
They describe the picker, never independent confirmation of holiday hours.
"""
from __future__ import annotations

import re
from datetime import date, datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

_LOCAL = ZoneInfo("America/Detroit")
_ID = re.compile(r"[A-Z0-9]{13}")
_SLUG = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DIALOG = '[role="dialog"][aria-label="Ordering availability"]'


def store_id_from_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.hostname and parts.netloc.lower() == parts.hostname:
        if parts.hostname in ("clover.com", "www.clover.com"):
            match = re.fullmatch(rf"/online-ordering/({_ID.pattern}|{_SLUG})/?", parts.path)
        elif parts.path in ("", "/", "/menu/all", "/menu/all/"):
            match = re.fullmatch(rf"({_SLUG})\.cloveronline\.com", parts.hostname)
        else:
            match = None
        if match and match[1] not in ("not-found", "www"):
            return match[1]
    raise ValueError("Expected a Clover merchant URL")


# Read only the mounted availability controls and their backing date/time props.
# In particular the dialog has no visible service label. Its scheduler context
# exposes orderType and disableDates. Never default to pickup if that changes.
_STATE = r"""() => {
    const doc = (window.wrappedJSObject || window).document;
    const modal = doc.querySelector('[role=dialog][aria-label="Ordering availability"]');
    const date = modal?.querySelector('#scheduled_date_input');
    const time = modal?.querySelector('#scheduled_time_drop');
    const clock = doc.querySelector('button[aria-label="open business hours"]');
    function* ancestors(el) {
        if (!el) return;
        const key = Object.keys(el).find(k => k.startsWith('__reactFiber$'));
        for (let f = el[key]; f; f = f.return) yield f;
    }
    const chain = [...ancestors(date || clock)];
    const owner = chain.find(f => f.memoizedProps?.merchant?.id);
    const m = owner?.memoizedProps.merchant;
    const pickup = Array.from(m?.services ?? []).filter(s => s.type === 'PICKUP');
    const result = {
        url: location.origin + location.pathname, observed_at: new Date().toISOString(),
        merchant: m && {
            id: m.id, slug: m.slug, uuid: m.merchantMeta?.merchantUuid,
            domain: m.merchantMeta?.domainName, timezone: m.timezone,
            pickup: pickup.length === 1 && pickup[0].enabled,
            online: m.onlineServices?.ONLINE_ORDERING?.enabled, checkout: m.isCheckoutEnabled,
            advance: m.scheduledOrdering?.enabled, max_days: m.scheduledOrdering?.maxDays
        }
    };
    if (!date || !time || !owner) return result;
    for (let hook = owner.memoizedState; hook; hook = hook.next) {
        const value = hook.memoizedState?.[0];
        if (value?.orderType && value.timezone && value.now) {
            result.mode = value.orderType;
            result.timezone = value.timezone;
        }
        if (value?.dateBoundaries && Array.isArray(value.disableDates)) {
            const bounds = value.dateBoundaries;
            result.calendar = {
                from_ms: bounds.startTimestamp, to_ms: bounds.endTimestamp,
                disabled: Array.from(value.disableDates)
            };
        }
    }
    const dates = chain.find(f => f.memoizedProps?.dateOptions)?.memoizedProps;
    const times = [...ancestors(time)].find(f => f.memoizedProps?.timeOptions)?.memoizedProps;
    const day = d => ({label:d?.displayValue, at:d?.dateObject?.toISOString()});
    result.dates = Array.from(dates?.dateOptions ?? [], day);
    result.selected = day(dates?.scheduleDate);
    result.displayed = date.value;
    result.timezone_times = times?.timezone;
    const button = time.closest('button[aria-label=Time]');
    const list = doc.getElementById(button?.getAttribute('aria-controls'));
    const enabled = el => el && el.getClientRects().length > 0 &&
        !el.closest(':disabled,[aria-disabled=true],[hidden],[inert],[data-disabled]');
    // The open list temporarily makes the submit button's parent inert.
    // Check the button's own state only. Never click it.
    result.ready = Array.from(modal.querySelectorAll("button"))
        .some(b => b.innerText.trim() === 'Schedule an order' &&
            !b.matches(':disabled,[aria-disabled=true],[data-disabled]') && b.getClientRects().length > 0);
    if (enabled(button) && button.getAttribute('aria-expanded') === 'true' &&
            list && modal.contains(list) && list.getAttribute('role') === 'listbox') {
        const options = Array.from(list.querySelectorAll('[role=option]'));
        result.times = Array.from(times?.timeOptions ?? [], (t,i) => ({
            label:t.displayValue, at:t.timeObject?.toISOString(),
            enabled:!!enabled(options[i]) && options[i].innerText.trim() === t.displayValue
        }));
    }
    return result;
}"""


def _local(timestamp):
    if isinstance(timestamp, str):
        try:
            instant = datetime.fromisoformat(timestamp)
            if instant.tzinfo:
                return instant.astimezone(_LOCAL)
        except (ValueError, OverflowError):
            pass
    return None


def _date_label(evidence, day):
    labels = [d.get("label") for d in evidence.get("dates", [])
              if (stamp := _local(d.get("at"))) and stamp.date() == day]
    if len(labels) == 1 and isinstance(labels[0], str):
        return labels[0]
    return None


def _unknown(reason):
    return {"signal": "unknown", "starts": [], "reason": reason}


def interpret(evidence: dict, store_id: str, day: date) -> dict:
    """Require a single branch, dated pickup context and matching rendered choices."""
    if "capture_error" in evidence or "http_status" in evidence:
        return _unknown("capture_failed")
    m = evidence.get("merchant")
    if not m:
        return _unknown("merchant_unavailable")
    mid, slug = m.get("id"), m.get("slug")
    try:
        resolved = store_id_from_url(evidence.get("url", ""))
    except ValueError:
        return _unknown("unexpected_storefront")
    if (not _ID.fullmatch(mid or "") or mid != m.get("uuid") or resolved != slug
            or store_id not in (slug, mid) or m.get("domain") != f"{slug}.cloveronline.com"
            or urlsplit(evidence["url"]).hostname != m["domain"]):
        return _unknown("merchant_mismatch")
    if evidence.get("day") != day.isoformat():
        return _unknown("date_mismatch")
    if m.get("timezone") != _LOCAL.key:
        return _unknown("timezone_mismatch")
    if not all(m.get(k) is True for k in ("online", "checkout", "pickup", "advance")):
        return _unknown("scheduled_pickup_unverified")
    observed = _local(evidence.get("observed_at"))
    if not observed or observed.date() > day:
        return _unknown("invalid_observation")
    days = m.get("max_days")
    # Clover includes today when computing the calendar from maxDays.
    if type(days) is not int or days < 1:
        return _unknown("scheduled_pickup_unverified")
    offset = (day - observed.date()).days
    if offset >= days:
        return _unknown("outside_horizon")
    if "selected" not in evidence:
        return _unknown("no_advance_picker")
    if evidence.get("mode") != "PICKUP":
        return _unknown("pickup_mode_unverified")
    if evidence.get("timezone") != _LOCAL.key:
        return _unknown("timezone_mismatch")
    cal = evidence.get("calendar", {})
    lo, hi = cal.get("from_ms"), cal.get("to_ms")
    if type(lo) is not int or type(hi) is not int:
        return _unknown("calendar_unverified")
    noon = datetime(day.year, day.month, day.day, 12, tzinfo=_LOCAL).timestamp() * 1000
    if not lo <= noon <= hi:
        return _unknown("outside_horizon")
    label = _date_label(evidence, day)
    if not isinstance(cal.get("disabled"), list):
        return _unknown("calendar_unverified")
    if day.isoformat() in cal["disabled"]:
        if label:
            return _unknown("conflicting_calendar")
        return {"signal": "disabled", "starts": [], "reason": "pickup_date_disabled"}
    if not label:
        return _unknown("date_not_found")
    short_date = f"{day:%b} {day.day}"
    expected = {0: "Today", 1: f"Tomorrow, {short_date}"}.get(offset, short_date)
    if label != expected:
        return _unknown("date_label_mismatch")
    selected = evidence["selected"]
    stamp = _local(selected.get("at"))
    if (not stamp or stamp.date() != day or selected.get("label") != label
            or evidence.get("displayed") != label):
        return _unknown("date_not_selected")
    if evidence.get("timezone_times") != _LOCAL.key:
        return _unknown("timezone_mismatch")
    if evidence.get("ready") is not True:
        return _unknown("schedule_control_disabled")
    starts = set()
    for option in evidence.get("times", []):
        if option.get("enabled") is not True:
            continue
        stamp = _local(option.get("at"))
        if (stamp and stamp.date() == day and not stamp.second and not stamp.microsecond
                and stamp.strftime("%I:%M %p").lstrip("0") == option.get("label")):
            starts.add(stamp.strftime("%H:%M"))
    if not starts:
        return _unknown("no_verified_times")
    return {"signal": "offered", "starts": sorted(starts), "reason": "pickup_time_options"}


def _click(page, control):
    control.hover(timeout=5000)
    page.wait_for_timeout(400)
    control.click(timeout=5000)


def capture(page, url: str, store_id: str, day: date) -> dict:
    """Inspect a single landing-page picker. Never submit the chosen schedule."""
    from playwright.sync_api import Error, TimeoutError

    if store_id_from_url(url) != store_id:
        raise ValueError("Unexpected Clover merchant")
    source = urlsplit(url)
    url = source._replace(query="", fragment="").geturl()
    if source.hostname in ("clover.com", "www.clover.com") and _ID.fullmatch(store_id):
        url += "?slug=false"

    def snapshot():
        return {**page.evaluate(_STATE), "day": day.isoformat()}

    evidence = {"day": day.isoformat()}
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=35000)
        if not response or not response.ok:
            return {**evidence, "http_status": response.status if response else None}
        dialog = page.locator(_DIALOG)
        date_input = dialog.locator("#scheduled_date_input")
        page.locator(f'button[aria-label="open business hours"], {_DIALOG}').first.wait_for(
            state="visible", timeout=15000)
        try:
            date_input.wait_for(state="visible", timeout=5000)
        except TimeoutError:
            return snapshot()
        evidence = snapshot()
        reason = interpret(evidence, store_id, day)["reason"]
        if reason == "date_not_selected":
            label = _date_label(evidence, day)
            _click(page, dialog.get_by_role("button", name="Date", exact=True))
            _click(page, dialog.get_by_role("option", name=label, exact=True))
            page.wait_for_function(
                "label => document.querySelector('#scheduled_date_input')?.value === label",
                arg=label, timeout=5000)
            evidence = snapshot()
            reason = interpret(evidence, store_id, day)["reason"]
        if reason == "no_verified_times":
            _click(page, dialog.get_by_role("button", name="Time", exact=True))
            dialog.get_by_role("option").first.wait_for(state="visible", timeout=5000)
            evidence = snapshot()
    except Error as exc:
        # A failed navigation or unavailable picker is not evidence of a closed date.
        evidence["capture_error"] = type(exc).__name__
    return evidence
