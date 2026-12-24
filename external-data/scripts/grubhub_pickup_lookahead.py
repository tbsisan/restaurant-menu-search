"""Read the Grubhub preorder picker's own pickup times, without applying an order."""
from __future__ import annotations

import re
from datetime import date
from urllib.parse import parse_qs, urlsplit


def store_id_from_url(url: str) -> str:
    parts = urlsplit(url)
    match = re.fullmatch(r"/restaurant/[A-Za-z0-9_-]+/([0-9]+)/?", parts.path)
    if (parts.scheme != "https" or parts.netloc.lower() not in {"www.grubhub.com", "grubhub.com"}
            or not match):
        raise ValueError("Expected a Grubhub restaurant URL with a numeric ID")
    return match[1]


def _picker_response(response):
    """Keep only scheduling fields. The full request includes location data."""
    url = urlsplit(response.url)
    match = re.fullmatch(r"/restaurants/v4/timepicker/([0-9]+)", url.path)
    if (url.scheme != "https" or url.netloc != "api-gtm.grubhub.com"
            or not match or response.request.method != "POST"):
        return None
    query = parse_qs(url.query)
    return {
        "restaurant_id": match[1], "status": response.status,
        "pickup": query.get("locationMode") == ["PICKUP"],
        "standard": query.get("orderType") == ["standard"],
    }


def _schedule(body):
    request = body["request"]
    return {
        "request": {key: request[key] for key in ("restaurant_id", "location_mode", "order_type")},
        "pickup_times": {
            day: [{"hour": row["hour"], "intervals": row["intervals"]} for row in rows]
            for day, rows in body["pickup_times"].items()
        },
    }


# Open stores start on the storefront. Closed stores may land directly in
# a delivery picker, or in pickup with a default future selection. "Clear"
# exposes the calendar inside that dialog. Never apply, update or order.
_NEXT = r"""used => {
    const visible = el => el && el.getClientRects().length;
    const get = id => [...document.querySelectorAll('[data-testid="' + id + '"]')].find(visible);
    const selected = el => el?.classList.contains('s-btn--selected') ||
                           el?.getAttribute('aria-pressed') === 'true';
    const click = id => {
        const el = get(id);
        if (!el || used.includes(id) || el.disabled) return false;
        const r = el.getBoundingClientRect();
        const hit = document.elementFromPoint(r.x + r.width/2, r.y + r.height/2);
        return (!hit || el.contains(hit)) && {click: id};
    };
    if (document.querySelector('#px-captcha,iframe[src*="captcha"]') ||
        /access denied|verify you are human|are you a (robot|human)|just a moment/i.test(document.title))
        return {error: 'challenge'};
    if (get('out-of-delivery-switch-pickup')) return click('out-of-delivery-switch-pickup');
    if ([...document.querySelectorAll('[role="dialog"] button')]
        .some(el => visible(el) && el.innerText.trim() === 'Switch to pickup'))
        return !used.includes('switch') && {click: 'switch'};
    if (get('when-for-header')) {
        const mode = get('apply-when-for')?.innerText.trim().toLowerCase();
        if (mode === 'delivery') return click('close-cart-edit-modal');
        if (mode !== 'pickup') return false;
        if (!selected(get('when-for-tab-later'))) return click('when-for-tab-later');
        const calendar = get('ghs-datepicker');
        if (!calendar) return click('clear-when-for-btn');
        const disabled = {};
        for (const el of calendar.querySelectorAll('button[data-testid^="datepicker-"]')) {
            const m = el.dataset.testid.match(/^datepicker-(\d{1,2})-(\d{1,2})-(\d{4})$/);
            if (m && visible(el))
                disabled[m[3]+'-'+m[2].padStart(2,'0')+'-'+m[1].padStart(2,'0')] = el.disabled;
        }
        if (!Object.keys(disabled).length) return false;
        const now = new Date();
        const today = [now.getFullYear(), String(now.getMonth()+1).padStart(2,'0'),
                       String(now.getDate()).padStart(2,'0')].join('-');
        const limit = get('when-for-header').innerText.match(/pickup time up to (\d+) days/i);
        return {mode, disabled, today, timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
                horizon: limit ? Number(limit[1]) : null};
    }
    if (get('cart-edit-modal')) {
        if (get('togglePickup') && !selected(get('togglePickup'))) return click('togglePickup');
        return click('whenfor-launcher');
    }
    if (get('modal-backdrop')) return false;
    if (get('order-method-radio-option-PICKUP') &&
        document.querySelector('input[name="orderMethod"]:checked')?.value !== 'PICKUP')
        return click('order-method-radio-option-PICKUP');
    return click('schedule-order-button');
}"""


def _open_calendar(page, store_id, actions):
    # A distance warning can mount just after the radio buttons. Start the
    # settling time at the first control, since initial page load varies.
    initial = page.wait_for_function(_NEXT, arg=actions, timeout=20000).json_value()
    if "click" not in initial:
        return initial
    page.wait_for_timeout(1900)
    # Each known control can be clicked at most once. Wait for the next
    # distinct UI state instead of trying dates or retrying a failed click.
    while True:
        if store_id_from_url(page.url) != store_id:
            return {"error": "wrong_store"}
        state = page.wait_for_function(_NEXT, arg=actions, timeout=12000).json_value()
        if "click" not in state:
            return state
        control = state["click"]
        button = (page.locator('[role="dialog"]').get_by_role("button", name="Switch to pickup", exact=True)
                  if control == "switch" else page.locator(f'[data-testid="{control}"]:visible'))
        button.hover(timeout=5000)
        page.wait_for_timeout(410)
        button.click(timeout=5000)
        actions.append(control)
        # Changing the order method can trigger an automatic preorder
        # modal after a short-lived, actionable storefront appears.
        page.wait_for_timeout(1900)


def capture(page, url: str, store_id: str, day: date) -> dict:
    from playwright.sync_api import Error as PlaywrightError

    if store_id_from_url(url) != store_id:
        raise ValueError("Grubhub store mismatch")
    evidence = {"day": day.isoformat(), "actions": []}
    responses = []

    def observe(response):
        source = _picker_response(response)
        if source:
            responses.append((source, response))

    page.on("response", observe)
    try:
        navigation = page.goto(url, wait_until="domcontentloaded", timeout=44000)
        if not navigation or not navigation.ok:
            return {**evidence, "error": "navigation_failed"}
        state = _open_calendar(page, store_id, evidence["actions"])
        if "error" in state:
            return {**evidence, **state}
        evidence["store_id"] = store_id_from_url(page.url)
        evidence["calendar"] = state
        if responses:
            source, response = responses[-1]
            evidence["source"] = source
            if source["status"] == 200 and source["pickup"] and source["standard"]:
                evidence.update(_schedule(response.json()))
    except PlaywrightError:
        evidence["error"] = "picker_unavailable"
    except (ValueError, KeyError, TypeError, AttributeError):
        evidence["error"] = "unexpected_response"
    finally:
        page.remove_listener("response", observe)
    return evidence


def _starts(rows):
    if not isinstance(rows, list):
        raise ValueError
    starts = set()
    for row in rows:
        hour, minutes = row["hour"], row["intervals"]
        if type(hour) is not int or not 0 <= hour < 24 or not isinstance(minutes, list):
            raise ValueError
        for minute in minutes:
            if type(minute) is not int or not 0 <= minute < 60:
                raise ValueError
            starts.add(f"{hour:02}:{minute:02}")
    return sorted(starts)


def interpret(evidence: dict, store_id: str, day: date) -> dict:
    def unknown(reason):
        return {"signal": "unknown", "starts": [], "reason": reason}

    target = day.isoformat()
    if evidence.get("day") != target:
        return unknown("wrong_date")
    if evidence.get("error"):
        return unknown(evidence["error"])
    try:
        ui, source = evidence["calendar"], evidence["source"]
        if source["status"] != 200:
            return unknown("timepicker_failed")
        if ui["mode"] != "pickup" or source["pickup"] is not True or source["standard"] is not True:
            return unknown("wrong_mode")
        request = evidence["request"]
        if not (evidence["store_id"] == source["restaurant_id"] == request["restaurant_id"] == store_id):
            return unknown("wrong_store")
        if request["location_mode"] != "PICKUP" or request["order_type"] != "standard":
            return unknown("wrong_mode")
        offset = (day - date.fromisoformat(ui["today"])).days
        if ui["timezone"] != "America/Detroit" or offset < 0:
            return unknown("wrong_local_date")
        # The Later calendar disables today even while pickup times are
        # available in a separate Today tab. It cannot decide same-day pickup.
        if offset == 0:
            return unknown("today_separate_tab")
        if type(ui.get("horizon")) is not int or offset > ui["horizon"]:
            return unknown("outside_verified_calendar")
        buttons = ui["disabled"]
        slots = {date.fromisoformat(d): _starts(rows) for d, rows in evidence["pickup_times"].items()}
        if slots.get(day):
            if buttons.get(target) is not False:
                return unknown("unverified_calendar_day")
            return {"signal": "offered", "starts": slots[day], "reason": "pickup_times"}
        if buttons.get(target) is True:
            return {"signal": "disabled", "starts": [], "reason": "pickup_day_disabled"}
        if target in buttons:
            return unknown("unverified_calendar_day")
        offered = [d for d in slots if slots[d] and buttons.get(d.isoformat()) is False]
        if offered and min(offered) < day < max(offered):
            return {"signal": "not_listed", "starts": [], "reason": "pickup_calendar_gap"}
        return unknown("outside_verified_calendar")
    except (KeyError, TypeError, ValueError, AttributeError):
        return unknown("incomplete_picker")
