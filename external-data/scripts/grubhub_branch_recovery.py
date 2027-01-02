"""Restore a verified Grubhub pickup branch before reading menu prices."""
from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

import requests

from grubhub_capture_control import restaurant_identity
from grubhub_order_mode import ControlFailure, DELIVERY_ONLY_SWITCH, ORDER_MODE_STATE_JS, PickupUnavailable
from harvest_location import public_address
from menu_browser_interactions import InteractionError, poll_until
from restaurant_address_matching import compare_streets, parse_street


PICKER = '[data-testid="menu-redirect-select-store-modal"]'
SWITCH = 'button:visible:has-text("Switch location")'
PIN = 'nav [data-testid="dropdown-toggle"] [role="button"]:has([data-testid="tag"])'
ADDRESS = 'nav input[placeholder="Enter an address"]'
OPTION = 'nav [data-testid="ghs-address-single-line-typeahead"] [role="option"]'
STATE_JS = r"""(() => {
 const visible = e => e.getClientRects().length && getComputedStyle(e).visibility === 'visible';
 const nodes = selector => [...document.querySelectorAll(selector)].filter(visible);
 const popup = nodes('[data-testid="menu-redirect-select-store-modal"]');
 const rows = popup.length===1 ? [...popup[0].querySelectorAll('[data-testid^="location-row-"]')]
    .filter(visible).map(row=>({
      id:row.dataset.testid.slice('location-row-'.length),
      street:row.innerText.trim().split('\n')[0],
      buttons:[...row.querySelectorAll('button[data-testid^="select-location-"]')]
        .filter(b=>visible(b)&&!b.disabled&&b.getAttribute('aria-disabled')!=='true')
        .map(b=>b.dataset.testid.slice('select-location-'.length))
    })) : [];
 const toggles = nodes('nav [data-testid="dropdown-toggle"] [role="button"]')
    .filter(e=>e.querySelector('[data-testid="tag"]'));
 const address = nodes('nav input[placeholder="Enter an address"]');
 const switches = nodes('button').filter(b=>/^switch location$/i.test(b.innerText.trim()));
 return {url:location.href, picker:popup.length, rows,
   switch_present:switches.length>0,
   switchable:switches.length===1&&!switches[0].disabled&&switches[0].getAttribute('aria-disabled')!=='true',
   blocked:nodes('[role="dialog"],[data-testid="modal-backdrop"],[data-testid="cart-edit-modal"]').length>0,
   signed_out:nodes('nav [data-testid="nav-sign-in"]').length===1,
   pin:toggles.length===1 && !!toggles[0].querySelector('use') &&
     toggles[0].querySelector('use').getAttribute('xlink:href')==='#position',
   input:address.length===1, suggestions:nodes('nav [data-testid="ghs-address-single-line-typeahead"] [role="option"]')
      .map(e=>e.innerText.trim().replace(/\s+/g,' '))};
})()"""


def _click(client, tab, selector):
    try:
        client.click(tab, selector, timeout_ms=6000)
        return True
    except requests.HTTPError as error:
        if error.response is not None and error.response.status_code in (409, 504):
            return False
        raise


def _suggestion(options, street, city):
    matches = []
    target = parse_street(street)
    if not target.number or not target.name or not city:
        return None
    for text in options:
        parts = [part.strip() for part in text.split(",")]
        if (len(parts) == 3 and parts[1].casefold() == city.casefold()
                and re.fullmatch(r"MI(?: \d{5})?", parts[2], re.I)
                and parse_street(parts[0]) == target):
            matches.append(text)
    return matches[0] if len(matches) == 1 else None


def _set_public_pin(client, tab, point, read):
    state = read()
    if state["picker"] == 1:
        client.press(tab, "Escape")
        state = poll_until(read, ready=lambda s: not s["picker"], timeout_s=3).value
    if state["blocked"] or state["picker"] or not state["signed_out"] or not state["pin"]:
        return False
    address = public_address(point)
    if not address or not _click(client, tab, PIN):
        return False
    opened = poll_until(read, ready=lambda s: s["input"], timeout_s=4)
    if not opened.ready or not opened.value["signed_out"]:
        return False
    street, city = address
    client.type_address(tab, ADDRESS, f"{street}, {city}, MI")

    def suggestion():
        state = read()
        if state["signed_out"] and state["input"] and not state["blocked"]:
            return _suggestion(state["suggestions"], street, city)

    match = poll_until(suggestion, timeout_s=6)
    if not match.ready or not _click(client, tab, OPTION + ':has(> div:text-is(' + json.dumps(match.value) + '))'):
        return False
    return poll_until(read, ready=lambda s: not s["input"] and not s["blocked"], timeout_s=5).ready


def _branch(url):
    parsed = urlsplit(url or "")
    if parsed.scheme == "https" and parsed.netloc in ("grubhub.com", "www.grubhub.com"):
        return restaurant_identity(url)


def _choose_branch(client, tab, url, address, point, original, *, allow_pin):
    wanted = _branch(url)
    other = original.diagnostics.get("restaurant_id")
    if (original.reason != "grubhub_branch_mismatch" or not wanted or not other or wanted == other
            or not client.proxy or client.route_verified is not True
            or _branch(client.evaluate(tab, "location.href")) != other):
        raise original

    def read():
        state = client.evaluate(tab, STATE_JS)
        if _branch(state["url"]) not in (other, wanted):
            raise original
        return state

    def wait_for_switch():
        return poll_until(read, ready=lambda s: s["picker"] or (s["switchable"] and not s["blocked"]),
                          timeout_s=3).value

    def clear_notice(state):
        if not state["blocked"] or state["picker"] or _branch(state["url"]) != other:
            raise original
        try:
            if not client.dismiss_modal(tab, preorder_notice_only=True):
                # The redirect's delivery-only modal covers Switch location.
                # This choice is only navigation. Never use this store's
                # availability, request or menu as evidence for the target.
                prompt = client.evaluate(tab, ORDER_MODE_STATE_JS)
                if (not state["signed_out"] or not state["switchable"]
                        or prompt.get("restaurant_id") != other or not prompt.get("request_matches_restaurant")
                        or not prompt.get("delivery_only") or not prompt.get("delivery_switch")
                        or not _click(client, tab, DELIVERY_ONLY_SWITCH)):
                    raise original
        except requests.HTTPError as exc:
            if exc.response is None or exc.response.status_code not in (409, 504):
                raise
            raise original from exc
        except InteractionError as exc:
            raise original from exc
        state = wait_for_switch()
        if _branch(state["url"]) != other or (state["blocked"] and not state["picker"]):
            raise original
        return state

    state = wait_for_switch()
    cleared = state["blocked"] and not state["picker"]
    if cleared:
        state = clear_notice(state)
    if state["picker"] > 1 or (state["blocked"] and not state["picker"]):
        raise original
    if not state["picker"] and state["switchable"]:
        if not _click(client, tab, SWITCH):
            # A late notice can intercept the click after the initial probe.
            # Never repeat an uncertain click without seeing that blocker.
            if cleared:
                raise original
            state = clear_notice(read())
            if state["picker"] > 1 or (not state["picker"] and
                                      (not state["switchable"] or not _click(client, tab, SWITCH))):
                raise original
    if state["picker"] or state["switchable"]:
        opened = poll_until(read, ready=lambda s: s["picker"] == 1 and s["rows"], timeout_s=6)
        if not opened.ready:
            raise original
        state = opened.value

    # An old resource timing entry can already mention the intended store.
    # Use an absolute browser time so that navigation can reset performance.now().
    since = client.evaluate(tab, "performance.timeOrigin + performance.now()")
    rows = [row for row in state["rows"] if row["id"] == wanted]
    if rows:
        if len(rows) != 1 or rows[0]["buttons"] != [wanted]:
            raise original
        street = (address or "").split(",")[0]
        if street and compare_streets(street, rows[0]["street"]).conflicting:
            raise original
        method = "switch_location"
        original.diagnostics["branch_recovery"] = method
        selector = (f'{PICKER} [data-testid="location-row-{wanted}"] '
                    f'button[data-testid="select-location-{wanted}"]')
        if not _click(client, tab, selector):
            raise original
    elif allow_pin:
        method = "public_address"
        original.diagnostics["branch_recovery"] = method
        if not _set_public_pin(client, tab, point, read):
            raise original
        original.diagnostics["public_pin_applied"] = True
        client.reopen_branch(tab, url)
    else:
        original.diagnostics["post_pin_picker"] = "target_absent" if state["picker"] else "no_switch"
        raise original

    arrived = poll_until(lambda: _branch(client.evaluate(tab, "location.href")),
                         ready=lambda store: store == wanted, timeout_s=10)
    if not arrived.ready:
        if arrived.value:
            original.diagnostics["restaurant_id"] = arrived.value
        raise original
    return method, since


def pickup_matches_branch(state, wanted):
    """Require the UI and most recent restaurant request to agree."""
    pickup_ui = state.get("selected") == "PICKUP" or (
        not state.get("selected") and not state.get("offered") and not state.get("delivery_header")
        and (state.get("pickup_header") or state.get("next_pickup_header") or state.get("order_settings_closed")))
    return (pickup_ui and state.get("restaurant_id") == wanted and state.get("request_matches_restaurant") is True
            and state.get("last_request_mode") == "PICKUP" and not state.get("blocked")
            and not state.get("pickup_prompt") and not state.get("delivery_address_prompt"))


def verify_fresh_pickup(client, tab, wanted, since, context):
    """Require new branch-specific pickup traffic before reading any catalog prices."""
    def verified(s):
        return pickup_matches_branch(s, wanted) and (s.get("request_started_ms") or 0) >= since

    check = poll_until(lambda: client.evaluate(tab, ORDER_MODE_STATE_JS), ready=verified, timeout_s=5)
    if not check.ready or not context.get("ui_verified") or context.get("selected_mode") != "pickup":
        reason = ("grubhub_branch_mismatch" if check.value.get("restaurant_id") != wanted
                  else "pickup_selection_unverified")
        raise ControlFailure("Grubhub could not verify pickup on the requested branch", reason, check.value)
    return dict(context, last_restaurant_request_mode="PICKUP")


def select_after_redirect(client, tab, wanted, since, select_mode):
    """Require fresh traffic from the selected store for either fulfillment mode."""
    try:
        context = select_mode()
    except PickupUnavailable as exc:
        # Only the caller's existing delivery-catalog policy may accept this
        # refusal. A pre-switch delivery response is never sufficient.
        if exc.reason != "delivery_only" or exc.diagnostics.get("restaurant_id") != wanted:
            raise

        def verified(s):
            return (s.get("restaurant_id") == wanted and s.get("request_matches_restaurant") is True
                    and s.get("last_request_mode") == "DELIVERY" and not s.get("blocked")
                    and "PICKUP" not in (s.get("offered") or []) and not s.get("delivery_address_prompt")
                    and not s.get("pickup_header") and not s.get("next_pickup_header")
                    and (s.get("request_started_ms") or 0) >= since)

        check = poll_until(lambda: client.evaluate(tab, ORDER_MODE_STATE_JS), ready=verified, timeout_s=5)
        if not check.ready:
            reason = ("grubhub_branch_mismatch" if check.value.get("restaurant_id") != wanted
                      else "pickup_selection_unverified")
            raise ControlFailure("No fresh delivery request for the selected branch", reason, check.value) from exc
        raise
    return verify_fresh_pickup(client, tab, wanted, since, context)


def recover_pickup_branch(client, tab, url, address, point, select_mode, original):
    """Prefer an exact store ID. A new public pin can change the list of stores."""
    wanted = _branch(url)
    other = original.diagnostics.get("restaurant_id")
    mismatch = original
    for allow_pin in (True, False):
        method = None
        try:
            method, since = _choose_branch(client, tab, url, address, point, mismatch, allow_pin=allow_pin)
            # The requested URL can appear briefly and then redirect again.
            context = select_after_redirect(client, tab, wanted, since, select_mode)
            return dict(context, branch_recovery=method, redirected_from=other,
                        public_pin_applied=method == "public_address" or not allow_pin)
        except ControlFailure as exc:
            if method:
                exc.diagnostics["branch_recovery"] = method
                exc.diagnostics["redirected_from"] = other
            if method == "public_address" or not allow_pin:
                exc.diagnostics["public_pin_applied"] = True
            if (not allow_pin or not exc.diagnostics.get("public_pin_applied")
                    or exc.reason != "grubhub_branch_mismatch"):
                raise
            # Only a newly available exact picker row may resolve a second
            # redirect. Never set a second pin or keep navigating in a loop.
            mismatch = exc


def pickup_reset_signal(error):
    """Only controls and the address bar can trigger a restart. Price conflicts stay failures."""
    if error.reason == "grubhub_branch_mismatch":
        return True
    return error.reason == "pickup_mode_mismatch" and (
        error.diagnostics.get("delivery_address_prompt") or error.diagnostics.get("selected") == "DELIVERY")


def fresh_branch_candidate(client, tab, url, error):
    """Only retry an actual redirect after exhausting the signed-out pin and picker."""
    proof = error.diagnostics
    other = proof.get("restaurant_id")
    wanted = _branch(url)
    if (error.reason != "grubhub_branch_mismatch" or not wanted or not other or other == wanted
            or proof.get("public_pin_applied") is not True
            or proof.get("post_pin_picker") not in ("no_switch", "target_absent")
            or not client.proxy or client.route_verified is not True):
        return False
    state = client.evaluate(tab, STATE_JS)
    if _branch(state["url"]) != other or not state["signed_out"]:
        return False
    # A late control, an ambiguous button or a picker still loading is
    # insufficient evidence that the shopper has no way to switch stores.
    if proof["post_pin_picker"] == "no_switch":
        return not (state["blocked"] or state["picker"] or state["switchable"] or state.get("switch_present"))
    return (state["picker"] == 1 and bool(state["rows"])
            and not any(row["id"] == wanted for row in state["rows"]))


def recover_pickup_reset(client, tab, url, address, point, select_mode, original):
    """Return to the controls and require a new pickup request, even on the same URL."""
    wanted = _branch(url)
    if not wanted or not client.proxy or client.route_verified is not True:
        raise original
    current = _branch(client.evaluate(tab, "location.href"))
    if not current:
        raise original
    # A native Home exposes the header and the offscreen Switch to pickup
    # button. The scroll traversal must also start at the top after recovery.
    def return_to_top():
        if client.evaluate(tab, "window.scrollY > 0"):
            client.press(tab, "Home")
            if not poll_until(lambda: client.evaluate(tab, "window.scrollY === 0"), timeout_s=3).ready:
                raise original

    since = client.evaluate(tab, "performance.timeOrigin + performance.now()")
    return_to_top()
    client._grubhub_restaurant_api_url = None
    client._grubhub_api_templates = {}
    try:
        if current != wanted:
            raise ControlFailure("Grubhub redirected while reading pickup prices",
                                 "grubhub_branch_mismatch", {"restaurant_id": current})
        context = verify_fresh_pickup(client, tab, wanted, since, select_mode())
    except ControlFailure as exc:
        if exc.reason != "grubhub_branch_mismatch":
            raise
        context = recover_pickup_branch(client, tab, url, address, point, select_mode, exc)
    return_to_top()
    return context
