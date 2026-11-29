"""Verify MealKeyWay native pickup and capture the observed read-only menu."""
from datetime import datetime, timezone
import json
import re
from zoneinfo import ZoneInfo

from mealkeyway_contract import MealKeywayError, aware, bind_location, pickup_context, source_url, storefront
from menu_browser_interactions import poll_until

READY_SECONDS = 18
POLL_SECONDS = .35
FETCH_SECONDS = 20

STATE = r"""() => {
  const visible = x => x && Boolean(x.getClientRects().length) && getComputedStyle(x).visibility !== "hidden";
  const nodes = selector => [...document.querySelectorAll(selector)].filter(visible);
  const text = selector => nodes(selector)[0]?.innerText?.trim() || "";
  const mode = nodes("#orderTypeTab_ONLINE_PICKUP")[0];
  const header = nodes(".orderTypesMainAction")[0];
  return {
    url:location.href, dialogs:nodes("[role=dialog]").map(x=>x.innerText.slice(0,500)),
    start:nodes("button").some(x=>x.innerText.trim()==="Start Order"),
    closed:nodes("button").some(x=>x.innerText.trim()==="See Menu"),
    modeAvailable:!!mode, pickupSelected:mode?.getAttribute("aria-selected") === "true",
    pickupSubmit:nodes("[role=dialog] .GA_Ordertypepop_PickupOrder").length > 0,
    asapChosen:nodes('.timeOptionsGroup [role=radio][aria-checked="true"]').some(x=>x.innerText.startsWith("ASAP")),
    summary:header?.innerText || "", orderWhen:text(".orderTypesTitle"), address:header?.lastElementChild?.innerText || "",
    dialogAddress:nodes("[role=dialog]").flatMap(x=>x.innerText.split("\n")).find(x=>/^\d+ .*, [A-Z]{2} \d{5}/.test(x)) || "",
    categories:nodes('[id^="category-header-"]').map(x=>x.innerText.trim()),
    categoryIds:nodes('[id^="category-header-"]').map(x=>x.id.slice("category-header-".length)),
    schedule:nodes("[role=dialog] .ui_select_current").map(x=>x.innerText.trim()),
    options:nodes("[role=option]").map(x=>x.innerText.trim()),
    menuRequests:performance.getEntriesByType("resource").map(x=>x.name).filter(x=>x.startsWith(location.origin + "/merchant/") && new URL(x).pathname.endsWith("/menu"))
  };
}"""

FETCH = """async url => {
  const started = new Date().toISOString();
  const r = await fetch(url, {credentials:"same-origin", redirect:"error", signal:AbortSignal.timeout(20000)});
  return {url:r.url,status:r.status,content_type:r.headers.get("content-type"),
          body:await r.text(),started_at:started,acquired_at:new Date().toISOString()};
}"""


def iso_now():
    return datetime.now(timezone.utc).isoformat()


def accepted_context(state, requested, zone):
    if state['dialogs'] or not state['orderWhen'].startswith('Pickup\n'):
        raise MealKeywayError('unverified_pickup', 'native order summary')
    when = state['orderWhen'].split('\n', 1)[1].strip()
    if re.fullmatch(r'ASAP(?: \([^\n]+\))?|\d+~\d+ Minutes', when, re.I):
        return pickup_context('pickup', None if requested == 'asap' else requested, None, kind='asap', verified=True)
    accepted = parse_scheduled_label(when, zone)
    if requested == 'asap':
        raise MealKeywayError('requested_pickup_time_mismatch')
    return pickup_context('pickup', requested, accepted.isoformat(), kind='scheduled', verified=True)


def parse_scheduled_label(label, zone):
    now = datetime.now(ZoneInfo(zone))
    match = re.fullmatch(r'(Today|Tomorrow) (\d{2}:\d{2} [AP]M)~\d{2}:\d{2} [AP]M', label)
    if match:
        from datetime import timedelta
        date = now.date() + timedelta(days=(match[1] == 'Tomorrow'))
        return datetime.combine(date, datetime.strptime(match[2], '%I:%M %p').time(), tzinfo=now.tzinfo)
    for layout in ('%m/%d at %I:%M %p', '%m/%d %I:%M %p'):
        try:
            wall = datetime.strptime(label, layout)
        except ValueError:
            continue
        return wall.replace(year=now.year, tzinfo=now.tzinfo)
    raise MealKeywayError('unverified_pickup', 'unrecognized native scheduling label')


class MealKeyWayBrowser:
    def __init__(self, client, tab):
        self.client, self.tab = client, tab

    def state(self):
        return self.client.evaluate(self.tab, STATE, timeout=10)

    def wait_for(self, predicate, code):
        result = poll_until(self.state, ready=predicate, timeout_s=READY_SECONDS, poll_s=POLL_SECONDS)
        if not result.ready:
            raise MealKeywayError(code)
        return result.value

    def click(self, selector):
        self.client.click(self.tab, selector)

    def prepare(self, identity, *, address, city, zone, requested):
        url = source_url(identity)
        state = self.wait_for(lambda s: url in s['menuRequests'] and s['categories'], 'native_hydration_timeout')
        before = self.get(url, state)
        if storefront(state['url']) != identity:
            raise MealKeywayError('identity_mismatch')
        if state['closed']:
            self.click('button:text-is("See Menu")')
            state = self.wait_for(lambda s: not s['closed'], 'native_hydration_timeout')
        if state['start']:
            self.click('button:text-is("Start Order")')
        elif not state['modeAvailable'] and not state['pickupSubmit']:
            self.click('.orderTypesMainAction')
        state = self.wait_for(lambda s: s['modeAvailable'] or s['pickupSubmit'], 'unverified_pickup')
        bound = bind_location(identity, address=address, city=city, timezone=zone,
                              native_address=state['dialogAddress'] or state['address'])
        if state['modeAvailable'] and not state['pickupSelected']:
            self.click('#orderTypeTab_ONLINE_PICKUP')
        if requested not in (None, 'asap'):
            self.select_schedule(aware(requested).astimezone(ZoneInfo(zone)))
        else:
            state = self.state()
            if requested == 'asap' and any('not available' in x.lower() for x in state['dialogs']):
                raise MealKeywayError('pickup_unavailable')
        state = self.state()
        if state['schedule']:
            self.click('[role=dialog] .GA_Ordertypepop_StartScheduleOrder')
        else:
            if not state['asapChosen']:
                raise MealKeywayError('unverified_pickup', 'no native ASAP selection')
            self.click('[role=dialog] .GA_Ordertypepop_PickupOrder')
        state = self.wait_for(lambda s: not s['dialogs'] and s['orderWhen'].startswith('Pickup\n'), 'unverified_pickup')
        context = accepted_context(state, requested, zone)
        after = self.get(url, state)
        verified = self.state()
        if (storefront(verified['url']) != identity or verified['address'] != state['address']
                or accepted_context(verified, requested, zone) != context):
            raise MealKeywayError('pickup_context_changed')
        return bound, context, before, after, verified

    def select_schedule(self, instant):
        self.click('.timeOptionsGroup span.GA_Ordertypepop_Schedulelater')
        state = self.wait_for(lambda s: len(s['schedule']) == 2, 'pickup_unavailable')
        local_today = datetime.now(instant.tzinfo).date()
        day = (instant.date() - local_today).days
        if day not in (0, 1):
            raise MealKeywayError('unsupported_schedule', 'verified date support is Today and Tomorrow')
        expected_day = 'Today' if day == 0 else 'Tomorrow'
        if state['schedule'][0] != expected_day:
            self.click('[role=dialog] .ui_select >> nth=0')
            days = self.wait_for(lambda s: s['options'], 'pickup_unavailable')['options']
            if expected_day not in days:
                raise MealKeywayError('pickup_unavailable', expected_day)
            self.click('[role=option]:text-is(' + json.dumps(expected_day) + ')')
            self.wait_for(lambda s: s['schedule'][0] == expected_day, 'pickup_unavailable')
        self.click('[role=dialog] .ui_select >> nth=1')
        times = self.wait_for(lambda s: s['options'], 'pickup_unavailable')['options']
        label = instant.strftime('%I:%M %p')
        selected, *other = [slot for slot in times if slot.startswith(label + '~')] or [None]
        if selected is None or other:
            raise MealKeywayError('pickup_unavailable', label)
        self.click('[role=option]:text-is(' + json.dumps(selected) + ')')
        self.wait_for(lambda s: s['schedule'] == [expected_day, selected], 'pickup_unavailable')

    def get(self, url, state):
        # Reuse the exact public resource the browser already requested.
        if url not in state['menuRequests']:
            raise MealKeywayError('unsupported_source_route')
        packet = self.client.evaluate(self.tab, '(' + FETCH + ')(' + json.dumps(url) + ')', timeout=FETCH_SECONDS + 5)
        if packet.get('url') != url:
            raise MealKeywayError('source_identity_mismatch')
        if packet.get('status') != 200:
            raise MealKeywayError('source_http_error', str(packet.get('status')))
        if not (packet.get('content_type') or '').lower().startswith('application/json'):
            raise MealKeywayError('unsupported_menu_schema', 'non-JSON menu')
        try:
            packet['body'] = json.loads(packet['body'])
        except (TypeError, ValueError):
            raise MealKeywayError('unsupported_menu_schema', 'invalid JSON') from None
        return packet
