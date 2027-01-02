"""Recover a Grubhub pickup redirect before any prices or options are read."""
from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

import requests

from grubhub_capture_control import restaurant_identity
from grubhub_order_mode import ControlFailure, ORDER_MODE_STATE_JS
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
 return {url:location.href, picker:popup.length, rows,
   switchable:nodes('button').filter(b=>!b.disabled&&/^switch location$/i.test(b.innerText.trim())).length===1,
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


def recover_pickup_branch(client, tab, url, address, point, select_mode, original):
    """Try the exact store button, then a public pin only if the store isn't offered."""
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
        # Only acknowledge an explicit no-preorders notice on the redirected
        # store. Never select a time or change its fulfillment settings.
        if not state["blocked"] or state["picker"] or _branch(state["url"]) != other:
            raise original
        try:
            if not client.dismiss_modal(tab, preorder_notice_only=True):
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
    else:
        method = "public_address"
        original.diagnostics["branch_recovery"] = method
        if not _set_public_pin(client, tab, point, read):
            raise original
        client.reopen_branch(tab, url)

    arrived = poll_until(lambda: _branch(client.evaluate(tab, "location.href")),
                         ready=lambda store: store == wanted, timeout_s=10)
    if not arrived.ready:
        raise original

    # Selecting a store can put the shopper back in delivery mode.
    try:
        context = select_mode()
    except ControlFailure as exc:
        exc.diagnostics["branch_recovery"] = method
        raise

    def verified(s):
        pickup_ui = s.get("selected") == "PICKUP" or (
            not s.get("selected") and not s.get("offered") and not s.get("delivery_header")
            and (s.get("pickup_header") or s.get("next_pickup_header") or s.get("order_settings_closed")))
        return (pickup_ui and s.get("restaurant_id") == wanted and s.get("request_matches_restaurant") is True
                and s.get("last_request_mode") == "PICKUP" and (s.get("request_started_ms") or 0) >= since
                and not s.get("blocked") and not s.get("pickup_prompt") and not s.get("delivery_address_prompt"))

    check = poll_until(lambda: client.evaluate(tab, ORDER_MODE_STATE_JS), ready=verified, timeout_s=5)
    if not check.ready or not context.get("ui_verified") or context.get("selected_mode") != "pickup":
        reason = ("grubhub_branch_mismatch" if check.value.get("restaurant_id") != wanted
                  else "pickup_selection_unverified")
        raise ControlFailure("Grubhub could not verify pickup after switching branches", reason,
                             dict(check.value, branch_recovery=method))
    return dict(context, branch_recovery=method, redirected_from=other, last_restaurant_request_mode="PICKUP")
