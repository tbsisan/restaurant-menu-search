"""Read the Grubhub preorder picker's own pickup times, without applying an order."""
from __future__ import annotations

import re
import time
from datetime import date
from urllib.parse import parse_qs, urlsplit

from pickup_navigation import goto_storefront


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
    // The distance warning can stay mounted behind the active pickup dialog.
    if (!get('when-for-header') && get('out-of-delivery-switch-pickup'))
        return click('out-of-delivery-switch-pickup');
    if (!get('when-for-header') && [...document.querySelectorAll('[role="dialog"] button')]
        .some(el => visible(el) && el.innerText.trim() === 'Switch to pickup'))
        return !used.includes('switch') && {click: 'switch'};
    const pickup = get('togglePickup') || get('order-method-radio-option-PICKUP');
    if (!pickup && (/^Delivery only\b/i.test(get('single-order-method-available-header')?.innerText.trim() || '') ||
        [...document.querySelectorAll('[role="dialog"]')]
            .some(el => visible(el) && /^This location is delivery[- ]only\b/i.test(el.innerText.trim()))))
        return {unavailable: 'delivery_only'};
    if (get('when-for-header')) {
        const mode = get('apply-when-for')?.innerText.trim().toLowerCase();
        if (mode === 'delivery') {
            if (used.includes('close-cart-edit-modal') && !pickup)
                return {unavailable: 'no_pickup_selector'};
            return click('close-cart-edit-modal');
        }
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
        // Reopening the same delivery schedule cannot verify pickup.
        if (used.includes('close-cart-edit-modal') && !pickup && get('whenfor-launcher'))
            return {unavailable: 'no_pickup_selector'};
        return click('whenfor-launcher');
    }
    if (get('modal-backdrop')) return false;
    if (get('order-method-radio-option-PICKUP') &&
        document.querySelector('input[name="orderMethod"]:checked')?.value !== 'PICKUP')
        return click('order-method-radio-option-PICKUP');
    return click('schedule-order-button');
}"""


# Retain only the UI state needed to explain a timeout. A Closed badge
# describes the current channel. It is never a reason to disable a date.
_CONTROLS = r"""storeId => {
    const shown = id => [...document.querySelectorAll('[data-testid="' + id + '"]')]
        .find(el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden');
    const mode = shown('apply-when-for')?.innerText.trim().toLowerCase();
    return {
        document: document.readyState,
        restaurant_request: performance.getEntriesByType('resource').some(entry => {
            const url = new URL(entry.name);
            return url.origin === 'https://api-gtm.grubhub.com' &&
                   url.pathname === '/restaurants/' + storeId;
        }),
        pickup_selected: document.querySelector('input[name="orderMethod"]:checked')?.value === 'PICKUP',
        closed_now: /^closed\b/i.test(shown('restaurant-order-settings')?.innerText.trim() || ''),
        mode: ['pickup', 'delivery'].includes(mode) ? mode : null,
        controls: ['order-method-radio-option-PICKUP','togglePickup','schedule-order-button',
          'whenfor-launcher','when-for-header','when-for-tab-later','ghs-datepicker',
          'out-of-delivery-switch-pickup','modal-backdrop'].filter(shown)
    };
}"""


def _open_calendar(page, store_id, evidence):
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    actions = evidence["actions"]
    evidence["stage"] = "initial_control"
    # A distance warning can mount just after the radio buttons. Start the
    # settling time at the first control, since initial page load varies.
    initial = page.wait_for_function(_NEXT, arg=actions, timeout=35000).json_value()
    if "click" not in initial:
        return initial
    page.wait_for_timeout(1900)
    # Each known control can be clicked at most once. Wait for the next
    # distinct UI state instead of trying dates or retrying a failed click.
    changed = set()
    attempted = set()
    while True:
        evidence["stage"] = "next_control"
        if store_id_from_url(page.url) != store_id:
            return {"error": "wrong_store"}
        state = page.wait_for_function(_NEXT, arg=actions, timeout=12000).json_value()
        if "click" not in state:
            return state
        control = state["click"]
        if control in attempted:
            return {"error": "unstable_picker"}
        button = (page.locator('[role="dialog"]').get_by_role("button", name="Switch to pickup", exact=True)
                  if control == "switch" else page.locator(f'[data-testid="{control}"]:visible'))
        # The automatic scheduling modal can replace the storefront between
        # choosing a button and reaching it. Follow a *different* active
        # control once per displaced target. Never repeat a completed click.
        evidence["control"] = control
        evidence["stage"] = "hover"
        try:
            button.hover(timeout=5000)
            page.wait_for_timeout(410)
            evidence["stage"] = "click"
            if store_id_from_url(page.url) != store_id:
                return {"error": "wrong_store"}
            if page.evaluate(_NEXT, actions) == state:
                attempted.add(control)
                button.click(timeout=5000)
                actions.append(control)
                page.wait_for_timeout(1900)
                continue
        except PlaywrightTimeout:
            if page.evaluate(_NEXT, actions) == state:
                raise
        if control in changed:
            return {"error": "unstable_picker"}
        changed.add(control)
        evidence.setdefault("displaced", []).append(control)


def capture(page, url: str, store_id: str, day: date) -> dict:
    from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeout

    if store_id_from_url(url) != store_id:
        raise ValueError("Grubhub store mismatch")
    evidence = {"day": day.isoformat(), "actions": [], "stage": "navigation"}
    start = time.monotonic()
    responses = []

    def observe(response):
        source = _picker_response(response)
        if source:
            responses.append((source, response))

    page.on("response", observe)
    try:
        navigation = goto_storefront(page, url, timeout=44000, evidence=evidence)
        evidence["navigation_s"] = round(time.monotonic() - start, 2)
        if not navigation or not navigation.ok:
            evidence["error"] = "navigation_failed"
            return evidence
        evidence["store_id"] = store_id_from_url(page.url)
        if evidence["store_id"] != store_id:
            evidence["error"] = "wrong_store"
            return evidence
        state = _open_calendar(page, store_id, evidence)
        evidence["store_id"] = store_id_from_url(page.url)
        if evidence["store_id"] != store_id:
            evidence["error"] = "wrong_store"
            return evidence
        if "error" in state or "unavailable" in state:
            evidence.update(state)
            return evidence
        evidence["stage"] = "response"
        evidence["calendar"] = state
        if responses:
            source, response = responses[-1]
            evidence["source"] = source
            if source["status"] == 200 and source["pickup"] and source["standard"]:
                evidence.update(_schedule(response.json()))
                evidence["stage"] = "complete"
    except PlaywrightError as exc:
        evidence["error"] = "picker_unavailable"
        evidence["failure"] = type(exc).__name__
        try:
            ui = page.evaluate(_CONTROLS, store_id)
            evidence["picker_state"] = ui
            if (isinstance(exc, PlaywrightTimeout) and evidence["stage"] in ("initial_control", "next_control")
                    and ui["document"] == "complete" and ui["restaurant_request"]
                    and store_id_from_url(page.url) == store_id and not responses):
                if ui["closed_now"] and not ui["controls"]:
                    evidence["unavailable"] = "closed_now_no_preorder"
                elif ui["pickup_selected"] and ui["controls"] == ["order-method-radio-option-PICKUP"]:
                    evidence["unavailable"] = "pickup_no_schedule_control"
                if "unavailable" in evidence:
                    evidence.pop("error")
        except (PlaywrightError, ValueError):
            pass
    except (ValueError, KeyError, TypeError, AttributeError):
        evidence["error"] = "unexpected_response"
    finally:
        page.remove_listener("response", observe)
        evidence["elapsed_s"] = round(time.monotonic() - start, 2)
        if responses:
            evidence["picker_sources"] = [s for s, _ in responses]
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
    if evidence.get("unavailable"):
        return unknown(evidence["unavailable"])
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


# After a verified menu traversal the page has already loaded and settled on
# pickup. Only expose the Later calendar. Never apply a time, switch mode or
# click into a cart from this optional check.
_CALENDAR_CONTROLS = frozenset({"schedule-order-button", "whenfor-launcher",
                                "when-for-tab-later", "clear-when-for-btn"})


def capture_open_pickup(client, tab, store_id):
    """Collect the UI half of the proof and the site's own response in the menu tab."""
    import json
    from datetime import datetime, timezone

    started = time.monotonic()
    evidence = dict(store_id=store_id, actions=[], observed_at=datetime.now(timezone.utc).isoformat())
    actions = evidence["actions"]

    def state():
        return client.evaluate(tab, f"({_NEXT})({json.dumps(actions)})", timeout=5)

    def failed(reason):
        evidence["error"] = reason
        return evidence

    def observe():
        response = client.pickup_observation(tab)
        if response.get("source", {}).get("status") in (401, 403, 429):
            evidence.update(source=response["source"], error="picker_refused")
        return response

    try:
        if not client.route_verified or not (client.egress_evidence or {}).get("verified"):
            return failed("unverified_route")
        if getattr(client, "pickup_observer_tab", None) != tab:
            return failed("observer_unavailable")
        if store_id_from_url(client.evaluate(tab, "location.href")) != store_id:
            return failed("wrong_store")
        # Catch a refusal from a closed-store picker already seen during menu setup.
        observe()
        if "error" in evidence:
            return evidence
        deadline = started + 20
        transition = time.monotonic() + 3
        while time.monotonic() < deadline:
            ui = state()
            if not ui:
                if time.monotonic() >= transition:
                    controls = client.evaluate(tab, f"({_CONTROLS})({json.dumps(store_id)})", timeout=5)
                    evidence["picker_state"] = controls
                    evidence["error"] = "no_schedule_control" if not actions else "picker_timeout"
                    observe()
                    return evidence
                time.sleep(.25)
                continue
            if "error" in ui or "unavailable" in ui:
                evidence.update(ui)
                return evidence
            if store_id_from_url(client.evaluate(tab, "location.href")) != store_id:
                return failed("wrong_store")
            control = ui.get("click")
            if not control:
                if ui.get("mode") != "pickup":
                    return failed("wrong_mode")
                evidence["calendar"] = ui
                response = observe()
                if store_id_from_url(client.evaluate(tab, "location.href")) != store_id:
                    return failed("wrong_store")
                if "error" not in evidence:
                    evidence.update(response)
                return evidence
            if control not in _CALENDAR_CONTROLS or control in actions:
                return failed("unexpected_picker_control")
            evidence["control"] = control
            if control == "schedule-order-button" and not actions and not evidence.get("returned_to_top"):
                # After scrolling a virtualized menu, centering the opener
                # automatically can leave it behind the sticky category bar.
                if client.evaluate(tab, "window.scrollY > 0", timeout=5):
                    client.press(tab, "Home")
                    evidence["returned_to_top"] = True
                    time.sleep(.8)
                    transition = time.monotonic() + 4
                    continue
            client.click(tab, f'[data-testid="{control}"]:visible', timeout_ms=5000)
            actions.append(control)
            time.sleep(.6)
            transition = time.monotonic() + 4
        evidence["error"] = "picker_timeout"
    except Exception as exc:
        # Preserve the verified menu on missing controls or a transport error.
        # AccessStop derives from SystemExit and still terminates the visit.
        evidence.update(error="picker_unavailable", failure=type(exc).__name__)
        if getattr(exc, "response", None) is not None:
            evidence["transport_status"] = exc.response.status_code
    finally:
        evidence["elapsed_s"] = round(time.monotonic() - started, 3)
    return evidence
