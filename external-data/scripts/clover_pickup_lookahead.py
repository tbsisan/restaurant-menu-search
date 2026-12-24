"""Read Clover's pre-cart Ordering availability dialog and replay its evidence.

Clover can generate these choices from ordinary weekly hours and lead time.
They describe the picker, never independent confirmation of holiday hours.
"""
from __future__ import annotations

import re
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from menu_browser_interactions import page_challenge_signal, poll_until
from pickup_navigation import goto_storefront

_LOCAL = ZoneInfo("America/Detroit")
_EASTERN = ZoneInfo("America/New_York")
_ID = re.compile(r"[A-Z0-9]{13}")
_SLUG = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DIALOG = '[role="dialog"][aria-label="Ordering availability"]'
_OLD_DIALOG = '[role="dialog"] [data-testid="scheduling-modal"]'
LOAD_TIMEOUT_MS = 180_000
OPEN_GRACE_S = 5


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
    const win = window.wrappedJSObject || window;
    const doc = win.document;
    const visible = el => !!el && el.getClientRects().length > 0 &&
        win.getComputedStyle(el).visibility !== 'hidden';
    const shown = selector => Array.from(doc.querySelectorAll(selector)).find(visible);
    const modal = shown('[role=dialog][aria-label="Ordering availability"]');
    const date = modal?.querySelector('#scheduled_date_input');
    const time = modal?.querySelector('#scheduled_time_drop');
    const clock = shown('button[aria-label="open business hours"]');
    const banner = shown('[data-testid="not-accepting-order-banner"]');
    function* ancestors(el) {
        if (!el) return;
        const key = Object.keys(el).find(k => k.startsWith('__reactFiber$') ||
            k.startsWith('__reactInternalInstance$'));
        for (let f = el[key]; f; f = f.return) yield f;
    }
    const text = el => el?.innerText.replace(/\s+/g, ' ').trim() || '';
    // The main-domain storefront can be an intermediate redirect or a
    // separate, older application. The latter uses buttons for both lists.
    if (['www.clover.com','clover.com'].includes(location.hostname)) {
        const panel = shown('[role="dialog"] [data-testid="scheduling-modal"]');
        const dialog = panel?.closest('[role=dialog]');
        const header = shown('h1');
        const notice = shown('[data-testid="closed-business-banner"]');
        const buttons = Array.from(panel?.querySelectorAll('button[type=button]') ?? []).filter(visible);
        const field = name => buttons.find(b => b.getAttribute('data-testid') === name);
        const d = field('date'), t = field('time');
        const chain = [...ancestors(d || header || notice)].map(f => f.memoizedProps);
        const m = chain.find(p => p?.value?.merchant?.merchantUuid)?.value.merchant;
        const mode = chain.find(p => p?.value?.isDelivery !== undefined)?.value;
        const services = Array.from(m?.services ?? []);
        const pickups = services.filter(s => s.type === 'PICKUP');
        const enabled = b => !!b && !b.closest(':disabled,[aria-disabled=true],[hidden],[inert],[data-disabled]');
        const submit = dialog?.querySelector('button[data-testid=submit][type=submit]');
        const street = m?.address?.address1;
        const message = text(notice) || text(panel).split(/\bDate\b/)[0].trim();
        return {
            url: location.origin + location.pathname, observed_at: new Date().toISOString(),
            controls: {document: doc.readyState, dialog: !!panel, date: !!d, time: !!t},
            ordering_banner: !panel && text(notice).slice(0,600) || null,
            merchant: m && {
                id: chain.find(p => p?.merchantUuid)?.merchantUuid, uuid: m.merchantUuid,
                slug: m.slug, street, timezone: m.timezone, name: text(header).slice(0,150),
                pickup: pickups.length === 1 ? pickups[0].enabled : null,
                online: m.onlineServices?.ONLINE_ORDERING?.enabled,
                advance: m.scheduledOrdering?.enabled, max_days: m.scheduledOrdering?.maxDays
            },
            legacy: {
                dialog: !!panel, notice: message.slice(0,600) || null,
                street_matches: !!street && text(header?.parentElement).toUpperCase().includes(street.toUpperCase()),
                accepting_orders: chain.find(p => p?.value?.isAcceptingOrders !== undefined)?.value.isAcceptingOrders,
                delivery: mode?.isDelivery, delivery_chosen: mode?.isDeliveryChosen, dine_in: mode?.isDineIn,
                other_service: services.some(s => s.enabled && !['PICKUP','DINE_IN','DELIVERY'].includes(s.type)),
                date_enabled: enabled(d), time_enabled: enabled(t),
                choices: buttons.filter(b => b !== d && b !== t && b.value && b.value === text(b))
                    .map(b => ({label: b.value, enabled: enabled(b)}))
            },
            displayed: text(d).match(/^Date (.+)$/)?.[1],
            ready: visible(submit) && enabled(submit) && text(submit) === 'Schedule an order'
        };
    }
    const chain = [...ancestors(date)];
    const hasMerchant = f => f.memoizedProps?.merchant?.id;
    const owner = chain.find(hasMerchant);
    // A disabled storefront can omit both the business hours icon and the
    // dialog. Other visible controls can identify it, but never prove a date.
    const merchantOwner = owner || [clock, banner, modal, shown('[data-testid="order-type-dropdown"]'),
        shown('[data-testid="cart-icon"]'), shown('h1')].map(el => [...ancestors(el)].find(hasMerchant)).find(Boolean);
    const m = merchantOwner?.memoizedProps.merchant;
    const pickup = Array.from(m?.services ?? []).filter(s => s.type === 'PICKUP');
    const result = {
        url: location.origin + location.pathname, observed_at: new Date().toISOString(),
        ordering_banner: banner?.innerText.replace(/\s+/g, ' ').trim().slice(0,600) || null,
        business_hours: text(clock).slice(0,160) || null,
        controls: {document: doc.readyState, hours: !!clock, dialog: !!modal,
                   date: !!date, time: !!time},
        merchant: m && {
            id: m.id, slug: m.slug, uuid: m.merchantMeta?.merchantUuid,
            domain: m.merchantMeta?.domainName, timezone: m.timezone,
            pickup: pickup.length === 1 ? pickup[0].enabled : null,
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


def _same_offsets(start: date, end: date) -> bool:
    """Compare actual instants on both sides of any DST transition."""
    instant = datetime.combine(start, datetime.min.time(), _LOCAL).astimezone(timezone.utc)
    last = datetime.combine(end, datetime.max.time(), _LOCAL).astimezone(timezone.utc)
    while instant <= last:
        if instant.astimezone(_EASTERN).utcoffset() != instant.astimezone(_LOCAL).utcoffset():
            return False
        instant += timedelta(hours=1)
    return True


_CLOCK = r"(?:0?[1-9]|1[0-2]):[0-5]\d [AP]M"


def _during_business_hours(evidence):
    # "Open today" can be displayed before opening. Use this only to
    # identify an idle pre-cart page, never to answer a dated query.
    controls = evidence.get("controls", {})
    if (controls.get("document") != "complete" or not controls.get("hours")
            or controls.get("dialog") is not False or controls.get("date") or controls.get("time")):
        return False
    match = re.fullmatch(rf"Open today ({_CLOCK}) [-–] ({_CLOCK})(?: (E[DS]T))?",
                         evidence.get("business_hours") or "")
    now = _local(evidence.get("observed_at"))
    if not match or not now or (match[3] and match[3] != now.tzname()):
        return False
    start, end = (datetime.strptime(s, "%I:%M %p").time() for s in match.group(1, 2))
    return start <= now.time() < end


def _legacy_date_label(evidence, day):
    observed = _local(evidence["observed_at"])
    offset = (day - observed.date()).days
    relative = {0: "Today", 1: "Tomorrow"}.get(offset)
    labels = {relative} if relative else set()
    # Check every printed component, including weekday and relative prefix.
    for month in {day.strftime("%b"), day.strftime("%B")}:
        for prefix in ("", day.strftime("%a"), day.strftime("%A"), relative):
            if prefix is None:
                continue
            for suffix in ("", f", {day.year}"):
                label = f"{month} {day.day}{suffix}"
                labels.add(f"{prefix}, {label}" if prefix else label)
    matches = [o for o in evidence["legacy"]["date_options"] if o.get("label") in labels]
    if len(matches) == 1 and matches[0].get("enabled") is True:
        return matches[0]["label"]
    return None


def _legacy_result(evidence, day):
    old = evidence["legacy"]
    if "date_options" not in old:
        return _unknown("date_options_unverified")
    label = _legacy_date_label(evidence, day)
    if not label:
        return _unknown("date_not_found")
    if evidence.get("displayed") != label:
        return _unknown("date_not_selected")
    if evidence.get("ready") is not True or old.get("time_enabled") is not True:
        return _unknown("schedule_control_disabled")
    starts = {datetime.strptime(o["label"], "%I:%M %p").strftime("%H:%M")
              for o in old.get("choices", []) if o.get("enabled") is True
              and re.fullmatch(_CLOCK, o.get("label") or "")}
    if not starts:
        return _unknown("no_verified_times")
    return {"signal": "offered", "starts": sorted(starts), "reason": "pickup_time_options"}


def interpret(evidence: dict, store_id: str, day: date) -> dict:
    """Require a single branch, dated pickup context and matching rendered choices."""
    if "capture_error" in evidence or "http_status" in evidence:
        return _unknown("capture_failed")
    if evidence.get("ordering_banner"):
        return _unknown("ordering_unavailable")
    m = evidence.get("merchant")
    if not m:
        return _unknown("merchant_unavailable")
    mid, slug = m.get("id"), m.get("slug")
    try:
        resolved = store_id_from_url(evidence.get("url", ""))
    except ValueError:
        return _unknown("unexpected_storefront")
    if not _ID.fullmatch(mid or "") or mid != m.get("uuid") or store_id not in (slug, mid):
        return _unknown("merchant_mismatch")
    host = urlsplit(evidence["url"]).hostname
    legacy = evidence.get("legacy")
    if legacy:
        if (host not in ("www.clover.com", "clover.com") or resolved not in (slug, mid)
                or not m.get("street") or legacy.get("street_matches") is not True):
            return _unknown("merchant_mismatch")
    elif resolved != slug or m.get("domain") != f"{slug}.cloveronline.com" or host != m["domain"]:
        return _unknown("merchant_mismatch")
    if evidence.get("day") != day.isoformat():
        return _unknown("date_mismatch")
    zone = m.get("timezone")
    if zone not in (_LOCAL.key, _EASTERN.key):
        return _unknown("timezone_mismatch")
    if (not all(m.get(k) is True for k in ("online", "pickup", "advance"))
            or (not legacy and m.get("checkout") is not True)):
        return _unknown("scheduled_pickup_unverified")
    observed = _local(evidence.get("observed_at"))
    if not observed or observed.date() > day:
        return _unknown("invalid_observation")
    days = m.get("max_days")
    # Clover includes today when computing the calendar from maxDays.
    if type(days) is not int or days < 1:
        return _unknown("scheduled_pickup_unverified")
    offset = (day - observed.date()).days
    if legacy:
        if (legacy.get("delivery") is not False or legacy.get("dine_in") is not False
                or legacy.get("delivery_chosen") is True or ("mode" in evidence and evidence["mode"] != "PICKUP")
                or legacy.get("other_service") is not False):
            return _unknown("pickup_mode_unverified")
        # Older captures saved isAcceptingOrders as merchant.checkout. It is
        # a current ordering flag, separate from enabled pickup and maxDays.
        accepting = legacy.get("accepting_orders", m.get("checkout"))
        if not legacy.get("dialog") and offset >= days:
            return _unknown("outside_horizon")
        if accepting is False:
            return _unknown("ordering_unavailable")
        if not legacy.get("dialog") or evidence.get("picker_timeout"):
            return _unknown("no_advance_picker")
        if accepting is not True:
            return _unknown("scheduled_pickup_unverified")
        if legacy.get("date_enabled") is not True:
            return _unknown("schedule_control_disabled")
    if offset >= days:
        return _unknown("outside_horizon")
    if zone == _EASTERN.key and not _same_offsets(observed.date(), day):
        return _unknown("timezone_mismatch")
    if legacy:
        return _legacy_result(evidence, day)
    if evidence.get("picker_timeout") or "selected" not in evidence:
        if _during_business_hours(evidence):
            return _unknown("open_no_pre_cart_picker")
        return _unknown("no_advance_picker")
    if evidence.get("mode") != "PICKUP":
        return _unknown("pickup_mode_unverified")
    if evidence.get("timezone") != zone or evidence.get("timezone_times") != zone:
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


def capture_legacy_day(page, evidence: dict, store_id: str, day: date) -> dict:
    """Inspect another day in the same main-domain modal, without submitting.

    The old UI puts option buttons inside the panel, with the submit button
    outside it. A previous day's Time list may still be open when we start.
    """
    from playwright.sync_api import Error, TimeoutError

    if evidence.get("capture_error") or not (evidence.get("legacy") or {}).get("dialog"):
        raise ValueError("Expected an active Clover scheduling dialog")
    stage = "legacy_availability"
    identity = (evidence.get("merchant") or {}).get("uuid")
    observed = _local(evidence.get("observed_at"))
    dates = None
    panel = page.locator(_OLD_DIALOG)
    metadata = {k: evidence[k] for k in ("navigation_s", "load_s", "load_timeout_s", "navigation_wait")
                if k in evidence}
    current = {**metadata, "day": day.isoformat()}

    def read():
        nonlocal current
        if page_challenge_signal(page.url, page.title()):
            current = {**current, "challenge": True, "capture_error": "challenge", "stage": stage}
        else:
            current = {**page.evaluate(_STATE), **metadata, "day": day.isoformat()}
            if identity != (current.get("merchant") or {}).get("uuid"):
                current.update(capture_error="merchant_changed", stage=stage)
            # Relative Today/Tomorrow labels cannot survive midnight safely.
            now = _local(current.get("observed_at"))
            if not observed or not now or now.date() != observed.date():
                current.update(capture_error="observation_day_changed", stage=stage)
        if dates is not None and current.get("legacy"):
            current["legacy"]["date_options"] = dates
        return current

    def choices(e):
        return (e.get("legacy") or {}).get("choices", [])

    def reason():
        return interpret(current, store_id, day)["reason"]

    def press(field, ready, *, option=None):
        nonlocal stage
        stage = "legacy_select_date" if option else f"legacy_{field}_options"
        if option:
            # The option is an exact label validated by _legacy_date_label.
            control = panel.locator(f'button[type=button][value="{option}"]').filter(
                has_text=re.compile(rf"^{re.escape(option)}$"))
        else:
            control = panel.locator(f'button[type=button][data-testid={field}]')
        _click(page, control)
        result = poll_until(read, ready=lambda e: e.get("capture_error") or ready(e),
                            timeout_s=5, poll_s=.25)
        if not result.ready:
            raise TimeoutError("Legacy Clover choice did not settle")

    try:
        read()
        if reason() not in ("date_options_unverified", "outside_horizon"):
            return current
        if reason() == "outside_horizon" and "date_options" in evidence["legacy"]:
            return current
        if choices(current) and all(re.fullmatch(_CLOCK, c["label"]) for c in choices(current)):
            press("time", lambda e: not choices(e))
        if reason() not in ("date_options_unverified", "outside_horizon"):
            return current
        if not choices(current):
            press("date", choices)
        if reason() not in ("date_options_unverified", "outside_horizon"):
            return current
        dates = choices(current)
        current["legacy"]["date_options"] = dates
        if reason() == "date_not_selected":
            label = _legacy_date_label(current, day)
            press("date", lambda e: e.get("displayed") == label and not choices(e), option=label)
        else:
            press("date", lambda e: not choices(e))
        if reason() == "no_verified_times":
            press("time", choices)
    except Error as exc:
        current.update(capture_error=type(exc).__name__, stage=stage)
    return current


def _settled(evidence, store_id, day):
    """A header alone can appear long before the scheduling dialog mounts."""
    if evidence.get("ordering_banner") or evidence.get("challenge"):
        return True
    merchant = evidence.get("merchant")
    if not merchant:
        return False
    if evidence.get("legacy"):
        controls = evidence.get("controls", {})
        if (controls.get("document") == "complete" and controls.get("dialog") is False
                and not evidence["legacy"].get("dialog")):
            reason = interpret(evidence, store_id, day)["reason"]
            if reason in ("outside_horizon", "ordering_unavailable"):
                return True
            if reason == "scheduled_pickup_unverified":
                return any(merchant.get(k) is False for k in ("online", "pickup", "advance"))
        return bool(controls.get("date") and controls.get("time") and evidence.get("displayed"))
    if any(merchant.get(k) is False for k in ("online", "checkout", "pickup", "advance")):
        return True
    if evidence.get("selected") and (not evidence.get("timezone") or not evidence.get("timezone_times")):
        return False
    if interpret(evidence, store_id, day)["reason"] in (
            "outside_horizon", "merchant_mismatch", "unexpected_storefront", "timezone_mismatch"):
        return True
    return bool(evidence.get("selected") and evidence.get("mode") and evidence.get("calendar")
                and evidence.get("dates") and evidence.get("displayed"))


def capture(page, url: str, store_id: str, day: date) -> dict:
    """Inspect a single landing-page picker. Never submit the chosen schedule."""
    from playwright.sync_api import Error

    if store_id_from_url(url) != store_id:
        raise ValueError("Unexpected Clover merchant")
    source = urlsplit(url)
    url = source._replace(query="", fragment="").geturl()
    if source.hostname in ("clover.com", "www.clover.com") and _ID.fullmatch(store_id):
        url += "?slug=false"

    landing = {"day": day.isoformat(), "load_timeout_s": LOAD_TIMEOUT_MS // 1000}
    started = time.monotonic()
    stage = "navigation"
    evidence = landing
    open_since = None

    def snapshot():
        nonlocal evidence
        evidence = {**page.evaluate(_STATE), **landing}
        return evidence

    def check():
        if page_challenge_signal(page.url, page.title()):
            return {**landing, "challenge": True}
        return snapshot()

    def ready(e):
        nonlocal open_since
        if _settled(e, store_id, day):
            return True
        if not e.get("business_hours") or interpret(e, store_id, day)["reason"] != "open_no_pre_cart_picker":
            open_since = None
            return False
        if open_since is None:
            open_since = time.monotonic()
        return time.monotonic() - open_since >= OPEN_GRACE_S

    try:
        response = goto_storefront(page, url, timeout=LOAD_TIMEOUT_MS, evidence=landing)
        landing["navigation_s"] = round(time.monotonic() - started, 2)
        if not response or not response.ok:
            return {**evidence, "stage": stage, "http_status": response.status if response else None}
        stage = "availability"
        result = poll_until(check, ready=ready,
                            timeout_s=max(0, LOAD_TIMEOUT_MS / 1000 - (time.monotonic() - started)),
                            poll_s=1)
        landing["load_s"] = round(time.monotonic() - started, 2)
        evidence = {**result.value, **landing}
        if evidence.get("challenge"):
            return {**evidence, "stage": stage, "capture_error": "challenge"}
        if not result.ready:
            evidence.update(stage=stage, picker_timeout=True)
            if not evidence.get("merchant"):
                evidence["capture_error"] = "TimeoutError"
            return evidence
        if (evidence.get("legacy") or {}).get("dialog"):
            return capture_legacy_day(page, evidence, store_id, day)
        reason = interpret(evidence, store_id, day)["reason"]
        if reason not in ("date_not_selected", "no_verified_times"):
            return evidence
        dialog = page.locator(_DIALOG)
        if reason == "date_not_selected":
            stage = "select_date"
            label = _date_label(evidence, day)
            _click(page, dialog.get_by_role("button", name="Date", exact=True))
            _click(page, dialog.get_by_role("option", name=label, exact=True))
            page.wait_for_function(
                "label => document.querySelector('#scheduled_date_input')?.value === label",
                arg=label, timeout=5000)
            evidence = snapshot()
            reason = interpret(evidence, store_id, day)["reason"]
        if reason == "no_verified_times":
            stage = "time_options"
            _click(page, dialog.get_by_role("button", name="Time", exact=True))
            dialog.get_by_role("option").first.wait_for(state="visible", timeout=5000)
            evidence = snapshot()
    except Error as exc:
        # A failed navigation or unavailable picker is not evidence of a closed date.
        evidence.update(capture_error=type(exc).__name__, stage=stage,
                        elapsed_s=round(time.monotonic() - started, 2))
    return evidence
