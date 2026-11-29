"""Read public storefront resources within one verified native carryout session."""
from datetime import datetime
import json
import re
from urllib.parse import urlsplit

from menu_browser_interactions import poll_until
from priority_commerce_contract import API, PriorityCommerceError, local_slot, storefront
from priority_commerce_data import FIELDS, parse_timed_catalog_url, parse_venue


STATE = r"""() => {
  const visible = element => element && element.getClientRects().length && !element.closest('[inert]');
  const dialogs = [...document.querySelectorAll('[role=dialog]')].filter(visible);
  const order = dialogs.find(d => d.innerText.includes('Order Details'));
  const buttons = [...document.querySelectorAll('button,[role=button]')];
  const chosen = order && [...order.querySelectorAll('input[type=radio]')].find(r => r.checked);
  const carryout = order && [...order.querySelectorAll('button')].find(b => /^carryout$/i.test(b.innerText.trim()));
  return {
    url: location.origin + location.pathname, title: document.title,
    observed_at: new Date().toISOString(),
    details_modal: Boolean(order),
    dialogs: dialogs.length,
    carryout_pressed: carryout?.getAttribute('aria-pressed') === 'true',
    selected_radio: chosen?.closest('mat-radio-button')?.innerText.trim() || chosen?.labels?.[0]?.innerText.trim() || '',
    start_enabled: Boolean(order && [...order.querySelectorAll('button')].some(b => b.innerText.trim() === 'Start Order' && !b.disabled)),
    browse: Boolean(order && [...order.querySelectorAll('button')].some(b => b.innerText.trim() === 'Browse Menu Only')),
    accepted_label: buttons.map(b => (b.innerText || b.textContent || '').trim())
      .find(label => /^carryout\s*-\s*today\s*@/i.test(label)) || '',
    resources: performance.getEntriesByType('resource').filter(r => r.initiatorType === 'xmlhttprequest' && r.name.startsWith('https://api.e-tab.com/api/v1/wo/venue/'))
      .map(r => ({url:r.name,status:r.responseStatus})),
  };
}"""
FETCH = """(async ([url, kind, fields]) => {
  const started_at = new Date().toISOString();
  let response;
  try {
    response = await fetch(url, {signal: AbortSignal.timeout(15000)});
  } catch (_) {
    return {network_error:true};
  }
  const content_type = response.headers.get('content-type');
  const base = {url:response.url,status:response.status,content_type,started_at};
  if (response.status !== 200 || !content_type?.includes('json')) return base;
  const pick = (obj, key) => !obj || typeof obj !== 'object' ? obj :
    Object.fromEntries(fields[key].split(' ').filter(k => Object.hasOwn(obj,k)).map(k => [k,obj[k]]));
  const map = (array, mapper) => Array.isArray(array) ? array.map(mapper) : array;
  let body;
  try { body = await response.json(); } catch (_) { return base; }
  base.finished_at = new Date().toISOString();
  if (kind === 'venue') {
    const data = body?.data;
    const venue = pick(data?.venue, 'venue');
    if (venue && Array.isArray(data.venue.timeAvailability)) {
      venue.timeAvailability = data.venue.timeAvailability.map(schedule => ({
        id:schedule.id,name:schedule.name,timeSegments:map(schedule.timeSegments,s=>({
          id:s.id,from:s.from,to:s.to,days:map(s.days,d=>({label:d.label,name:d.name,value:d.value}))
        }))
      }));
    }
    return {...base,body:{data:{venue,isOpen:data?.isOpen,localResponseTime:data?.localResponseTime,
      hours:map(data?.hours,h=>({openTime:h.openTime,closeTime:h.closeTime,dayName:h.dayName,isToday:h.isToday,workingTimeSlots:h.workingTimeSlots})),
      finalHours:data?.finalHours}}};
  }
  if (kind === 'catalog') return {...base,body:{isMenuActive:body?.isMenuActive,
    data:map(body?.data,c=>({...pick(c,'category'),items:map(c.items,i=>pick(i,'card'))}))}};
  return {...base,body:{...pick(body,'detail'),modifierGroups:map(body?.modifierGroups,g=>({
      ...pick(g,'group'),modifiers:map(g.modifiers,m=>pick(m,'choice'))
  }))}};
})"""


def clock_label(label):
    match = re.search(r"(?i)\b(\d{1,2}:\d{2})\s*(am|pm)", label)
    if not match:
        return None
    try:
        return datetime.strptime(match[1] + match[2].upper(), "%I:%M%p").strftime("%H:%M")
    except ValueError:
        return None


def native_matches(state, target, context):
    return (state.get("url") == target.url and not state.get("details_modal")
            and clock_label(state.get("accepted_label", "")) == context["time"]
            and bool(re.match(r"(?i)^carryout\s*-\s*today\s*@", state.get("accepted_label", ""))))


def venue_slot_matches(location, context):
    slot = local_slot(context["date"], context["time"])
    label = slot.strftime("%m/%d/%Y %I:%M %p")
    return location["venue"].get("venueOnline") is True and any(
        day.get("isToday") is True and label in day.get("workingTimeSlots", ())
        for day in location.get("source_hours") or []
    )


def resource(state, target, kind, skip=()):
    for entry in reversed(state.get("resources", [])):
        url = entry["url"]
        if url in skip or entry["status"] not in (0, 200):
            continue
        path = urlsplit(url).path
        if kind == "venue" and re.fullmatch(fr"/api/v1/wo/venue/{target.organization}/[a-z0-9-]+/currentInfo", path):
            return url
        if kind == "catalog":
            try:
                parse_timed_catalog_url(url, target)
                return url
            except PriorityCommerceError:
                continue
        if kind == "preview" and path == f"/api/v1/wo/venue/{target.venue_id}/menu":
            return url
    return None


class Browser:
    def __init__(self, client, tab, target, pacing, max_requests):
        self.client = client
        self.tab = tab
        self.target = target
        self.pacing = pacing
        self.max_requests = max_requests
        self.requests = 0

    def state(self):
        return self.client.evaluate(self.tab, STATE, timeout=15)

    def wait_for(self, ready):
        result = poll_until(self.state, ready=ready, timeout_s=20, poll_s=.4, max_attempts=51)
        if not result.ready:
            raise PriorityCommerceError("native_context_unverified")
        return result.value

    def get(self, url, kind):
        if self.requests >= self.max_requests:
            raise PriorityCommerceError("source_request_limit")
        self.pacing.pause("request")
        self.requests += 1
        packet = self.client.evaluate(self.tab, f"{FETCH}({json.dumps([url, kind, FIELDS])})", timeout=25)
        if packet.get("network_error"):
            raise PriorityCommerceError("source_network_error")
        if packet.get("url") != url:
            raise PriorityCommerceError("source_destination_mismatch")
        if packet.get("status") != 200:
            raise PriorityCommerceError("source_http_error", status=packet.get("status"))
        if not isinstance(packet.get("body"), dict):
            raise PriorityCommerceError("invalid_source_document")
        return packet

    def prepare(self, get):
        initial = self.wait_for(lambda state: resource(state, self.target, "venue")
                                and (state["details_modal"] or state["accepted_label"]))
        if not initial["details_modal"]:
            self.client.click(self.tab, 'button.asap-text:visible')
            initial = self.wait_for(lambda state: state["details_modal"])
        venue_url = resource(initial, self.target, "venue")
        venue_packet = get(venue_url, "venue")
        venue = parse_venue(venue_packet["body"], self.target)
        venue_slug = venue["venue"].get("slug")
        if urlsplit(venue_url).path != f"/api/v1/wo/venue/{self.target.organization}/{venue_slug}/currentInfo":
            raise PriorityCommerceError("venue_route_mismatch")
        initial = self.wait_for(lambda state: resource(state, self.target, "preview")
                                and state["details_modal"] and (state["start_enabled"] or state["browse"]))
        if not initial["start_enabled"]:
            return initial, venue_packet, None, resource(initial, self.target, "preview")
        if not initial["carryout_pressed"]:
            raise PriorityCommerceError("native_carryout_unverified")
        expected = clock_label(initial["selected_radio"])
        if not initial["selected_radio"].startswith("ASAP") or not expected:
            raise PriorityCommerceError("native_asap_unverified")
        old = {r["url"] for r in initial["resources"]}
        self.client.click(self.tab, 'role=button[name="Start Order"]')
        accepted = self.wait_for(lambda state: not state["details_modal"] and state["accepted_label"]
                                 and resource(state, self.target, "catalog", old))
        url = resource(accepted, self.target, "catalog", old)
        context = parse_timed_catalog_url(url, self.target)
        if context["time"] != expected or not native_matches(accepted, self.target, context):
            raise PriorityCommerceError("native_accepted_slot_mismatch")
        if not venue_slot_matches(venue, context):
            raise PriorityCommerceError("native_slot_missing_from_venue")
        return initial, venue_packet, context, url

    def proof(self, context):
        state = self.state()
        if not native_matches(state, self.target, context):
            raise PriorityCommerceError("native_pickup_context_changed")
        current = resource(state, self.target, "catalog")
        if not current or parse_timed_catalog_url(current, self.target) != context:
            raise PriorityCommerceError("catalog_context_changed")
        return {key: state[key] for key in ("url", "observed_at", "accepted_label", "details_modal")}

    def open_item(self, category, card, context):
        self.proof(context)
        heading = json.dumps(category, ensure_ascii=False)
        item = json.dumps(card["name"], ensure_ascii=False)
        native = self.client.evaluate(self.tab, f"""() => [...document.querySelectorAll('.inner-item')].flatMap(section => {{
            const normalize = text => text?.trim().toLowerCase();
            if (normalize(section.querySelector('h2')?.innerText) !== normalize({heading})) return [];
            return [...section.querySelectorAll('button.item')].flatMap(button =>
                normalize(button.querySelector('.item-name')?.innerText) === normalize({item})
                ? [{{id:button.id,amount:button.querySelector('.amount')?.innerText}}] : []);
        }})""", timeout=15)
        if len(native) != 1 or not re.fullmatch(r"menu-category-\d+-item-\d+", native[0]["id"]):
            raise PriorityCommerceError("native_item_ambiguous")
        self.client.click(self.tab, "#" + native[0]["id"])
        expected = self.target.detail_url(card["category_id"], card["item_id"])
        def observed(state):
            if state["dialogs"] != 1:
                return None
            return next((r["url"] for r in reversed(state["resources"])
                         if r["url"].split("?")[0] == expected and r["status"] in (0, 200)), None)

        return observed(self.wait_for(observed)), native[0]["amount"]

    def close_item(self):
        self.client.click(self.tab, 'button[aria-label="Back to menu"]')
        self.wait_for(lambda state: state["dialogs"] == 0)
