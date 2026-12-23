"""Read-only public Five Star API transport and native pickup interaction."""
from datetime import datetime, timedelta
import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit
from zoneinfo import ZoneInfo

import requests

from activemenus_contract import API_PATH, ORIGIN, SourceError, identifier, pickup_slot, storefront
from menu_browser_interactions import close_dialog, dismiss_blockers, poll_until

NAV = "app-location-header .location-input:visible"
SAVE = "#save_order_settings:visible"
TIME = ".os-time-row:visible"
CONTEXT_FIELDS = {"language", "date", "time", "type"}
MENU_FIELDS = {"include_estore", "shift", "dow", "dlid", "language", "time"}

STATE = r"""(() => {
 const shown = el => !!el && el.getBoundingClientRect().width > 0 && el.getBoundingClientRect().height > 0;
 const all = selector => [...document.querySelectorAll(selector)].filter(shown);
 const text = selector => all(selector).map(e => e.innerText.trim()).find(Boolean) || "";
 const root = location.origin + "/rest_api/lightning/v1/";
 const resources = performance.getEntriesByType("resource")
   .map(e => ({url:e.name, start:e.startTime, finish:e.responseEnd}))
   .filter(e => e.url.startsWith(root) && !/token|authorization|session|api.?key/i.test(e.url))
   .slice(-100);
 const cookie = all("button,ion-button").filter(e => /^(accept all cookies|accept cookies)$/i.test(e.innerText.trim())
   && e.closest('[role="dialog"],ion-modal,[id*="cookie"],[class*="cookie"]'));
 return {url:location.origin+location.pathname, observed_at:new Date().toISOString(), merchant:text(".media-heading").split("\n")[0],
   address:text("h5.restaurant-address"), fulfillment:text("app-location-header .address-label"),
   scheduler:all("#save_order_settings").length === 1, time_open:!!all(".os-time-option").length,
   modes:all(".os-pill").map(e => e.innerText.trim()), time_label:text(".os-time-label"),
   current_time:text(".os-time-value"), active_day:text(".os-date-chip--active"), day_chips:all(".os-date-chip:not(.os-date-chip--cal)").map(e => e.innerText.trim()),
   choices:all(".os-time-opt-label").map(e => e.innerText.trim()),
   cookie:cookie.length === 1 ? cookie[0].innerText.trim() : null,
   native_cards:all(".menu-card-title").length, resources};
})()"""

FETCH = r"""async ({url, reload}) => {
  const origin = "https://www.fivestar.express";
  const fail = code => ({transport_error:code});
  if (location.origin !== origin || !url.startsWith(origin + "/rest_api/lightning/v1/")) return fail("source_origin_mismatch");
  const bundle = [...new Set([...document.scripts].map(e => e.src).filter(
    src => /^https:\/\/www\.fivestar\.express\/glue\/main\.[a-f0-9]+\.js$/.test(src)))];
  if (bundle.length !== 1) return fail("anonymous_storefront_configuration_unverified");
  const started_at = new Date().toISOString();
  let reply, token;
  try {
    const code = await fetch(bundle[0], {credentials:"same-origin", redirect:"error",
      signal:AbortSignal.timeout(12000), cache:reload ? "reload" : "force-cache"});
    if (!code.ok) return fail("anonymous_storefront_configuration_unavailable");
    const matches = [...new Set(Array.from((await code.text()).matchAll(/this\.api_token="([^"]+)"/g), m => m[1]))];
    if (matches.length !== 1) return fail("anonymous_storefront_configuration_unverified");
    token = matches[0];
    reply = await fetch(url, {credentials:"same-origin", redirect:"error", signal:AbortSignal.timeout(15000),
       headers:{Authorization:"Bearer " + matches[0], "api-source":"glue", "Content-Type":"application/json"}});
  } catch (_) {
    return fail("source_network_error");
  }
  const content_type = reply.headers.get("content-type") || "";
  let body, malformed = false;
  try {
    body = JSON.parse(await reply.text(), (key,value) =>
      /token|authorization|password|api.?key|cookie|session/i.test(key) ? undefined :
      typeof value === "string" ? value.replaceAll(token, "[redacted]").replace(/\bBearer\s+[^\s]+/gi,"[redacted]") : value);
  } catch (_) {
    body = null;
    malformed = true;
  }
  return {url:reply.url,status:reply.status,content_type,body,malformed,started_at,finished_at:new Date().toISOString()};
}"""


def instant(value):
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is not None:
            return parsed
    except (TypeError, ValueError):
        pass
    raise SourceError("invalid_acquisition_timestamp")


def source_route(url, target):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != "www.fivestar.express" or not parsed.path.startswith(API_PATH):
        raise SourceError("source_origin_mismatch")
    parts = parsed.path[len(API_PATH):].split("/")
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    query = dict(pairs)
    if len(query) != len(pairs) or parsed.fragment:
        raise SourceError("invalid_source_query")
    rid = target.restaurant_id
    if len(parts) == 6 and parts[:2] == ["restaurant", rid] and set(query) == CONTEXT_FIELDS:
        if parts[2:6] == ["11", "22", "ABCD", "12345"]:
            return "initial_stub", parts, query
        identifier(parts[2])
        if not re.fullmatch(r"[A-Z]+", parts[3]) or not re.fullmatch(r"[0-9]{5}", parts[5]):
            raise SourceError("invalid_restaurant_route")
        return "restaurant", parts, query
    if parts == ["restaurant", rid, "menu"] and set(query) <= MENU_FIELDS:
        if ("dlid" not in query or not query.get("shift") or "dow" not in query
                or query.get("include_estore") != "Y"):
            raise SourceError("invalid_contextual_route")
        identifier(query["dlid"])
        return "contextual", parts, query
    if len(parts) == 3 and parts[0] == "menu" and parts[2] == "skip-options" and query == {"restaurant": rid}:
        identifier(parts[1])
        return "ordinary", parts, query
    if len(parts) == 4 and parts[:2] == ["menu", "menu-item"] and parts[3] == rid and set(query) <= {"language"}:
        identifier(parts[2])
        return "detail", parts, query
    raise SourceError("unsupported_source_route")


def resource(state, target, kind, *, after=-1):
    for entry in reversed(state["resources"]):
        if entry["finish"] <= 0 or entry["start"] <= after:
            continue
        try:
            actual, _, query = source_route(entry["url"], target)
        except SourceError:
            continue
        if actual == kind and (kind != "restaurant" or query.get("type") == "TAKEOUT"):
            return entry
    return None


def native_slot(label, date, timezone):
    match = re.fullmatch(r"Pickup\s*>\s*([0-9]{1,2}:[0-9]{2}(?:\s*[AP]M)?),\s*([0-9]{1,2})/([0-9]{1,2})", label, re.I)
    if not match or (int(match[2]), int(match[3])) != (date.month, date.day):
        return None
    try:
        clock = parse_clock(match[1])
    except SourceError:
        return None
    return datetime.combine(date, clock, tzinfo=ZoneInfo(timezone))


def parse_clock(value):
    if isinstance(value, str):
        for pattern in ("%H:%M", "%I:%M %p", "%I:%M%p"):
            try:
                return datetime.strptime(value.strip().upper(), pattern).time()
            except ValueError:
                continue
    raise SourceError("invalid_source_time")


def prove_context(state, target, restaurant_url, contextual_url, restaurant, timezone, requested=None):
    kind, path, query = source_route(restaurant_url, target)
    menu_kind, _, menu = source_route(contextual_url, target)
    if kind != "restaurant" or menu_kind != "contextual" or query["type"] != "TAKEOUT":
        raise SourceError("fulfillment_context_unverified")
    observed = instant(state["observed_at"]).astimezone(ZoneInfo(timezone))
    try:
        date = datetime.strptime(query["date"], "%m/%d/%Y").date()
    except ValueError as error:
        raise SourceError("invalid_pickup_context_date") from error
    if (storefront(state["url"]) != target or state["scheduler"] or state["merchant"] != restaurant["name"]
            or not all(value.casefold() in state["address"].casefold() for value in restaurant["address"].values())
            or path[5] != restaurant["address"]["zip"] or menu["dlid"] != restaurant["delivery_location_id"]
            or path[3] != menu["shift"] or menu["dow"] != date.strftime("%A").upper()):
        raise SourceError("restaurant_or_context_identity_mismatch")
    if query["time"] == "ASAP":
        if (requested not in (None, "asap") or date != observed.date()
                or not re.fullmatch(r"Pickup\s*>\s*ASAP", state["fulfillment"], re.I)
                or menu.get("time") not in (None, "", "ASAP")):
            raise SourceError("native_asap_unverified")
        slot = None
    else:
        effective = datetime.combine(date, parse_clock(query["time"]), tzinfo=ZoneInfo(timezone))
        slot = native_slot(state["fulfillment"], date, timezone)
        if (requested == "asap" or not slot or slot != effective or slot <= observed
                or requested is not None and pickup_slot(requested) != slot
                or parse_clock(menu.get("time")) != slot.time()):
            raise SourceError("native_scheduled_pickup_unverified")
    return {"order_mode":"pickup", "kind":"scheduled" if slot else "asap",
            "pickup_at":slot.isoformat() if slot else None, "timezone":timezone,
            "service_date":date.isoformat(), "shift":menu["shift"], "market":path[2],
            "delivery_location_id":menu["dlid"], "menu_id":restaurant["menu_id"],
            "inventory_time":menu.get("time")}


class Browser:
    def __init__(self, client, tab, target, pacing, request_limit, wait_seconds=24):
        self.client = client
        self.tab = tab
        self.target = target
        self.pacing = pacing
        self.remaining = request_limit
        self.wait_seconds = wait_seconds

    def state(self):
        state = self.client.evaluate(self.tab, STATE)
        if not isinstance(state, dict) or storefront(state.get("url")) != self.target:
            raise SourceError("unsupported_storefront_navigation")
        return state

    def wait(self, ready, reason):
        result = poll_until(self.state, ready=ready, timeout_s=self.wait_seconds, poll_s=.5)
        if not result.ready:
            raise SourceError(reason)
        return result.value

    def blocker(self):
        label = self.state()["cookie"]
        return {"kind":"cookie_notice", "selector":f"text={json.dumps(label)}"} if label else None

    def click(self, selector, expected):
        try:
            self.client.click(self.tab, selector)
        except requests.HTTPError as error:
            if error.response is None or error.response.status_code != 409:
                raise
            try:
                message = error.response.json().get("error", "")
            except ValueError:
                raise error
            if message not in {"Click target moved or became disabled; retry with a fresh target",
                               "Click target became obscured; retry with a fresh target"} or not expected(self.state()):
                raise
            # REST reports these after movement and before pressing. Verify the
            # native state survived and make one new humanized attempt.
            self.client.click(self.tab, selector)

    def prepare(self, requested, timezone):
        dismiss_blockers(self.client, self.tab, self.blocker)
        def ready(state):
            return (state["native_cards"] and resource(state, self.target, "restaurant")
                    and resource(state, self.target, "contextual") and state["fulfillment"].startswith("Pickup"))
        initial = self.wait(ready, "native_pickup_catalog_unavailable")
        observed = instant(initial["observed_at"]).astimezone(ZoneInfo(timezone))
        if re.fullmatch(r"Pickup\s*>\s*ASAP", initial["fulfillment"], re.I) and requested in (None, "asap"):
            return initial
        if requested == "asap":
            raise SourceError("native_asap_unverified")
        slot = (pickup_slot(requested).astimezone(ZoneInfo(timezone)) if requested
                else native_slot(initial["fulfillment"], observed.date(), timezone))
        if slot is None and requested is None:
            slot = native_slot(initial["fulfillment"], observed.date() + timedelta(days=1), timezone)
        if slot is None or slot <= observed:
            raise SourceError("native_scheduled_pickup_unverified")
        cursor = max(entry["start"] for entry in initial["resources"])
        self.click(NAV, lambda state: not state["scheduler"] and state["fulfillment"] == initial["fulfillment"])
        opened = self.wait(lambda state: state["scheduler"] and state["day_chips"] and state["modes"],
                           "native_scheduler_missing")
        if "Pickup" not in opened["modes"]:
            raise SourceError("native_scheduler_pickup_unavailable")
        if "pickup" not in opened["time_label"].casefold():
            self.click('.os-pill:text-is("Pickup"):visible', lambda state:"Pickup" in state["modes"] and state["scheduler"])
            opened = self.wait(lambda state: state["scheduler"] and "pickup" in state["time_label"].casefold(),
                               "native_scheduler_pickup_not_selected")
        labels = {f"{slot.month}/{slot.day}", f"{slot:%b} {slot.day}", f"{slot:%b %d}"}
        matches = [i for i, chip in enumerate(opened["day_chips"]) if chip.splitlines()[-1] in labels]
        if len(matches) != 1:
            raise SourceError("unsupported_native_pickup_date")
        if opened["day_chips"][matches[0]] != opened["active_day"]:
            self.click(f".os-date-chip:visible:not(.os-date-chip--cal) >> nth={matches[0]}",
                       lambda state: state["scheduler"] and state["day_chips"] == opened["day_chips"])
            self.wait(lambda state: state["active_day"] == opened["day_chips"][matches[0]],
                      "native_scheduled_date_not_selected")
        self.click(TIME, lambda state: state["scheduler"] and not state["time_open"])
        choices = self.wait(lambda state: state["choices"], "native_pickup_times_missing")["choices"]
        matching = []
        for choice in choices:
            try:
                if parse_clock(choice) == slot.time():
                    matching.append(choice)
            except SourceError:
                continue
        if len(matching) != 1:
            raise SourceError("native_scheduled_slot_unavailable")
        self.click(f".os-time-option:visible >> text={json.dumps(matching[0])}",
                   lambda state: state["scheduler"] and matching[0] in state["choices"])
        self.wait(lambda state: state["current_time"] == matching[0] and not state["time_open"],
                  "native_scheduled_slot_not_selected")
        self.click(SAVE, lambda state: state["scheduler"] and state["current_time"] == matching[0])
        return self.wait(lambda state: not state["scheduler"] and native_slot(state["fulfillment"], slot.date(), timezone) == slot
                         and resource(state, self.target, "restaurant", after=cursor)
                         and resource(state, self.target, "contextual", after=cursor), "native_scheduled_context_not_applied")

    def close_scheduler(self):
        """Close the native order-settings modal cleanly with Escape if it is still open."""
        try:
            if self.state().get("scheduler"):
                close_dialog(self.client, self.tab, lambda: bool(self.state().get("scheduler")), max_presses=2)
        except Exception:
            pass

    def prepare_window(self, *, service_date, window_start_min, window_end_min, preferred_min, timezone):
        """Switch pickup time via the native scheduler to the best offered slot inside a shift window.

        Returns ``(state, chosen_slot_iso, None)`` on success, or ``(None, None, reason)``
        when the requested date or time window is not offered in the native scheduler
        (after closing the modal cleanly so the tab remains usable).
        """
        from datetime import date as dt_date
        dismiss_blockers(self.client, self.tab, self.blocker)
        target_date = dt_date.fromisoformat(service_date) if isinstance(service_date, str) else service_date
        initial = self.state()
        if initial["scheduler"]:
            self.close_scheduler()
            initial = self.state()
        if initial["scheduler"]:
            return None, None, "native_scheduler_stuck_open"
        observed = instant(initial["observed_at"]).astimezone(ZoneInfo(timezone))
        cursor = max((entry["start"] for entry in initial["resources"]), default=-1)
        self.click(NAV, lambda state: not state["scheduler"] and state["fulfillment"] == initial["fulfillment"])
        opened = self.wait(lambda state: state["scheduler"] and state["day_chips"] and state["modes"],
                           "native_scheduler_missing")
        if "Pickup" not in opened["modes"]:
            self.close_scheduler()
            return None, None, "native_scheduler_pickup_unavailable"
        if "pickup" not in opened["time_label"].casefold():
            self.click('.os-pill:text-is("Pickup"):visible', lambda state: "Pickup" in state["modes"] and state["scheduler"])
            opened = self.wait(lambda state: state["scheduler"] and "pickup" in state["time_label"].casefold(),
                               "native_scheduler_pickup_not_selected")
        labels = {f"{target_date.month}/{target_date.day}", f"{target_date:%b} {target_date.day}", f"{target_date:%b %d}"}
        matches = [i for i, chip in enumerate(opened["day_chips"]) if chip.splitlines()[-1] in labels]
        if len(matches) != 1:
            self.close_scheduler()
            return None, None, "date_outside_native_chips"
        if opened["day_chips"][matches[0]] != opened["active_day"]:
            self.click(f".os-date-chip:visible:not(.os-date-chip--cal) >> nth={matches[0]}",
                       lambda state: state["scheduler"] and state["day_chips"] == opened["day_chips"])
            self.wait(lambda state: state["active_day"] == opened["day_chips"][matches[0]],
                      "native_scheduled_date_not_selected")
        self.click(TIME, lambda state: state["scheduler"] and not state["time_open"])
        choices = self.wait(lambda state: state["choices"], "native_pickup_times_missing")["choices"]
        tz = ZoneInfo(timezone)
        candidates = []
        for choice in choices:
            try:
                clock = parse_clock(choice)
            except SourceError:
                continue
            cand_dt = datetime.combine(target_date, clock, tzinfo=tz)
            cand_min = clock.hour * 60 + clock.minute
            if cand_dt <= observed:
                continue
            if window_start_min <= cand_min < window_end_min:
                candidates.append((cand_min, choice, cand_dt))
        if not candidates:
            self.close_scheduler()
            return None, None, "no_native_slot_in_shift_window"
        buffered = [c for c in candidates if c[0] <= window_end_min - 15]
        pool = buffered or candidates
        _, chosen_label, chosen_dt = min(pool, key=lambda c: (abs(c[0] - preferred_min), c[0]))
        self.click(f".os-time-option:visible >> text={json.dumps(chosen_label)}",
                   lambda state: state["scheduler"] and chosen_label in state["choices"])
        self.wait(lambda state: state["current_time"] == chosen_label and not state["time_open"],
                  "native_scheduled_slot_not_selected")
        self.click(SAVE, lambda state: state["scheduler"] and state["current_time"] == chosen_label)
        final_state = self.wait(
            lambda state: not state["scheduler"] and native_slot(state["fulfillment"], target_date, timezone) == chosen_dt
            and resource(state, self.target, "restaurant", after=cursor)
            and resource(state, self.target, "contextual", after=cursor),
            "native_scheduled_context_not_applied",
        )
        return final_state, chosen_dt.isoformat(), None

    def get(self, url, kind, *, reload=False):
        selected, _, _ = source_route(url, self.target)
        if selected != kind:
            raise SourceError("source_route_kind_mismatch")
        if self.remaining <= 0:
            raise SourceError("source_request_limit")
        self.remaining -= 1
        self.pacing.pause("request")
        packet = self.client.evaluate(self.tab, f"({FETCH})({json.dumps({'url': url, 'reload': reload})})", timeout=35)
        if not isinstance(packet, dict):
            raise SourceError("invalid_source_document")
        if packet.get("transport_error"):
            raise SourceError(packet["transport_error"])
        if packet.get("url") != url or instant(packet["started_at"]) > instant(packet["finished_at"]):
            raise SourceError("invalid_source_packet")
        return packet

    def ordinary_url(self, menu_id):
        return (f"{ORIGIN}{API_PATH}menu/{identifier(menu_id)}/skip-options"
                f"?restaurant={self.target.restaurant_id}")

    def detail_url(self, item, context_url):
        _, _, query = source_route(context_url, self.target)
        language = {"language":query["language"]} if "language" in query else {}
        return (f"{ORIGIN}{API_PATH}menu/menu-item/{identifier(item)}/{self.target.restaurant_id}"
                + (f"?{urlencode(language)}" if language else ""))
