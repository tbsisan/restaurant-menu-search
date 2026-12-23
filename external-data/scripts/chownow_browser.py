"""Provider-specific interaction and request evidence for ChowNow's web app."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from chownow_contract import ACCEPT, ChowNowError, api_url, app_name, aware, local_time, storefront, verify_restaurant
from chownow_daypart import snap_picker_time
from chownow_menu_data import verify_native_cards
from menu_browser_interactions import dismiss_blockers, poll_until
from menu_target_identity import normalized_address

STATE = Path(__file__).with_name('chownow_native_state.js').read_text()
DATE = 'select[aria-label="Select Pickup date"]'
TIME = 'select[aria-label="Select Pickup time"]'
UPDATE = '[data-testid="UpdateFulfillment"]'
PICKUP = '[data-testid="PickupButton"]'
WHEN = '[data-testid="OpenFulfillmentTime"] button'
OTHER = 'button:text-is("Select Another Time")'
READY_SECONDS = 12
FETCH_SECONDS = 25
STARTUP_SECONDS = 24
MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
DAYS = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')


def iso_now():
    return datetime.now(timezone.utc).isoformat()


def native_label(instant):
    return (f'{DAYS[instant.weekday()]}, {MONTHS[instant.month - 1]} {instant.day} at '
            f'{instant.hour % 12 or 12}:{instant.minute:02d} {"PM" if instant.hour >= 12 else "AM"}')


def accepted_label(state, instant):
    label = native_label(instant)
    when = state['when']
    if when == label:
        return True
    if not when or not when.startswith(('Today at ', 'Tomorrow at ')) or not state.get('observedAt'):
        return False
    observed_day = aware(state['observedAt']).astimezone(instant.tzinfo).date()
    relative = (instant.date() - observed_day).days
    if relative not in (0, 1):
        return False
    return when == ('Today' if relative == 0 else 'Tomorrow') + ' at ' + label.split(' at ', 1)[1]


def verify_native(state, identity, kind, token):
    observed = storefront(state['url'])
    if observed != {key: identity[key] for key in observed}:
        raise ChowNowError('identity_mismatch', 'native storefront')
    if normalized_address(identity['street']) not in normalized_address(state['addressHeader']):
        raise ChowNowError('identity_mismatch', 'native address')
    if (not state['pickup'] or state['delivery'] or state['closedNotice'] or state['start']
            or state['date'] or not state['cards']):
        raise ChowNowError('pickup_unverified')
    when = state['when']
    if kind == 'asap':
        if not when or not re.fullmatch(r'(?:ASAP|As soon as possible)(?:\s+\([^)]+\))?', when, re.I):
            raise ChowNowError('pickup_unverified', 'native announcement does not establish ASAP')
    elif not accepted_label(state, local_time(token, identity['timezone'])):
        raise ChowNowError('pickup_time_mismatch', 'native header')


class ChowNowBrowser:
    def __init__(self, client, tab, scope):
        self.client, self.tab, self.scope = client, tab, scope
        self.last_state = None
        self.last_packet = None
        self.last_restaurant = None

    def state(self):
        self.last_state = self.client.evaluate(self.tab, STATE)
        if not isinstance(self.last_state, dict):
            raise ChowNowError('unsupported_storefront', 'missing browser state')
        return self.last_state

    def poll(self, ready, code='pickup_unverified'):
        result = poll_until(self.state, ready=ready, timeout_s=READY_SECONDS, poll_s=.35)
        if not result.ready:
            raise ChowNowError(code)
        return result.value

    def click(self, selector):
        self.client.click(self.tab, selector)

    def app_headers(self, state):
        bundle = state['bundle']
        if not bundle:
            raise ChowNowError('unsupported_storefront', 'missing app bundle')
        expression = r"""async url => {
          const response = await fetch(url, {signal: AbortSignal.timeout(25000)});
          if (!response.ok || response.url !== url) return null;
          const source = await response.text();
          return source.match(/Accept:`application\/json version=\$\{[^}]*"3\.0"\}.{0,180}?"X-CN-App-Info":`\$\{[^}]+\}\/([\d.]+)`/)?.[1] ?? null;
        }"""
        # Public bundle names and versions can change between storefront navigations.
        version = self.client.evaluate(self.tab, f'({expression})({json.dumps(bundle)})', timeout=FETCH_SECONDS + 5)
        if not isinstance(version, str) or not re.fullmatch(r'\d+(?:\.\d+)+', version):
            raise ChowNowError('wrong_api_version_or_channel', 'unrecognized frontend request recipe')
        app = app_name(self.scope)
        return {'Accept': ACCEPT, 'Content-Type': 'application/json; charset=UTF-8',
                'X-CN-App-Info': f'{app}/{version}'}

    def get(self, url, headers):
        if urlsplit(url).netloc != 'api.chownow.com':
            raise ChowNowError('request_context_mismatch')
        expression = """async (url, headers) => {
          const started = new Date().toISOString();
          try {
            const response = await fetch(url, {credentials:'include', redirect:'error', headers,
              signal:AbortSignal.timeout(25000)});
            return {url:response.url, status:response.status, content_type:response.headers.get('content-type'),
              body:await response.text(), started_at:started, finished_at:new Date().toISOString()};
          } catch (error) {
            return {error:error.name, started_at:started, finished_at:new Date().toISOString()};
          }
        }"""
        packet = self.client.evaluate(self.tab, f'({expression})({json.dumps(url)}, {json.dumps(headers)})',
                                      timeout=FETCH_SECONDS + 5)
        packet.update(request={'url': url, 'headers': headers})
        self.last_packet = packet
        if packet.get('error'):
            raise ChowNowError('source_transport_error', packet['error'])
        if packet['url'] != url:
            raise ChowNowError('request_context_mismatch')
        if packet['status'] != 200:
            raise ChowNowError('source_http_error', str(packet['status']))
        if not (packet['content_type'] or '').lower().startswith('application/json'):
            raise ChowNowError('unsupported_menu_schema', 'unexpected content type')
        try:
            return json.loads(packet['body'])
        except (TypeError, ValueError):
            raise ChowNowError('unsupported_menu_schema', 'invalid JSON') from None

    def select(self, selector, key, value):
        setting = self.last_state[key]
        valid = [option['value'] for option in setting['options']]
        if value not in valid:
            raise ChowNowError('pickup_time_unavailable', value)
        if setting['value'] == value:
            return
        self.click(selector)
        if setting['value'] in valid:
            distance = valid.index(value) - valid.index(setting['value'])
        else:
            distance = valid.index(value) + 1
        for _ in range(abs(distance)):
            self.client.press(self.tab, 'ArrowDown' if distance > 0 else 'ArrowUp')
        self.client.press(self.tab, 'Enter')
        self.poll(lambda row: row.get(key) and row[key]['value'] == value, 'pickup_time_mismatch')

    def prepare(self, *, street, city, timezone_name, requested):
        hydrated = poll_until(self.state, ready=lambda state: state['bundle'] and bool(state['cards']),
                              timeout_s=STARTUP_SECONDS, poll_s=.35)
        initial = hydrated.value
        if not hydrated.ready:
            raise ChowNowError('native_hydration_timeout' if initial['bundle'] else 'unsupported_storefront')
        if storefront(initial['url']) != self.scope:
            raise ChowNowError('identity_mismatch', 'redirect')
        dismiss_blockers(self.client, self.tab, lambda: (
            {'kind': 'cookie banner', 'selector': '#onetrust-accept-btn-handler'} if self.state()['cookie'] else None))
        headers = self.app_headers(initial)
        source = self.get(api_url(self.scope), headers)
        self.last_restaurant = source
        identity = verify_restaurant(self.scope, source, street=street, city=city, timezone=timezone_name)
        pickup = source['fulfillment']['pickup']
        initial = self.state()
        if not initial['pickup'] and initial['delivery'] and not initial['start']:
            self.click(PICKUP)
            initial = self.poll(lambda state: state['pickup'] or bool(state['date']))
        if not initial['when'] and not initial['start'] and not initial['date']:
            self.last_context = {'kind': 'preview', 'token': pickup.get('next_available_time')}
            return identity, headers, self.last_context, pickup
        is_asap = requested in (None, 'asap') and not initial['start'] and re.match(
            r'^(ASAP|As soon as possible)', initial['when'] or '', re.I)
        if is_asap and pickup.get('is_available_now') is True and source.get('allows_order_for_now') is True:
            self.last_context = {'kind': 'asap', 'token': None}
        else:
            if requested == 'asap':
                raise ChowNowError('pickup_time_unavailable', 'ASAP')
            if not initial['date']:
                self.click(OTHER if initial['start'] else WHEN)
                self.poll(lambda row: bool(row['date'] and row['time']))
            if requested:
                desired = aware(requested).astimezone(ZoneInfo(identity['timezone']))
                if desired.second or desired.microsecond:
                    raise ChowNowError('pickup_time_mismatch', 'source precision is one minute')
                token = desired.strftime('%Y%m%d%H%M')
                self.select(DATE, 'date', token[:8])
                self.select(TIME, 'time', token[8:])
            else:
                token = self.last_state['date']['value'] + self.last_state['time']['value']
            instant = local_time(token, timezone_name)
            if (instant <= datetime.now(timezone.utc) or
                    not any(day.get('date') == instant.date().isoformat() for day in pickup.get('hours', []))
                    and not any(day.get('date') == instant.date().isoformat()
                                for day in (source.get('order_ahead') or {}).get('days', []))):
                raise ChowNowError('pickup_time_unavailable')
            self.click(UPDATE)
            self.poll(lambda row: not row['date'] and accepted_label(row, instant))
            self.last_context = {'kind': 'scheduled', 'token': token, 'accepted_at': instant.isoformat()}
        verify_native(self.state(), identity, **{key:self.last_context[key] for key in ('kind','token')})
        return identity, headers, self.last_context, pickup

    def select_scheduled_slot(
        self,
        *,
        identity,
        pickup,
        source,
        token,
        range_start_min=None,
        range_end_min=None,
        snap_tolerance_minutes=30,
    ):
        """Switch the active tab to another scheduled pickup slot without reloading the app."""
        if not isinstance(token, str) or not re.fullmatch(r'\d{12}', token):
            raise ChowNowError('pickup_time_mismatch', 'expected 12-digit slot token')
        current = self.state()
        if not current['pickup'] and current['delivery'] and not current['start']:
            self.click(PICKUP)
            current = self.poll(lambda row: row['pickup'] or bool(row['date']))
        if not current['date']:
            if current['start']:
                self.click(OTHER)
            elif current['when']:
                self.click(WHEN)
            else:
                raise ChowNowError('pickup_time_unavailable', 'no fulfillment time control')
            current = self.poll(lambda row: bool(row['date'] and row['time']), 'pickup_time_unavailable')

        date_options = [opt['value'] for opt in (current['date'].get('options') or [])]
        target_date = token[:8]
        if target_date not in date_options:
            raise ChowNowError('pickup_time_unavailable', f'date {target_date} not offered')
        self.select(DATE, 'date', target_date)

        time_state = (self.last_state or {}).get('time') or {}
        time_options = [opt['value'] for opt in (time_state.get('options') or [])]
        chosen_hhmm = snap_picker_time(
            token[8:],
            time_options,
            range_start_min=range_start_min,
            range_end_min=range_end_min,
            tolerance_minutes=snap_tolerance_minutes,
        )
        if chosen_hhmm is None:
            raise ChowNowError('pickup_time_unavailable', f'time {token[8:]} not offered')
        self.select(TIME, 'time', chosen_hhmm)

        actual_token = target_date + chosen_hhmm
        instant = local_time(actual_token, identity['timezone'])
        if (instant <= datetime.now(timezone.utc) or
                not any(day.get('date') == instant.date().isoformat() for day in pickup.get('hours', []))
                and not any(day.get('date') == instant.date().isoformat()
                            for day in ((source or {}).get('order_ahead') or {}).get('days', []))):
            raise ChowNowError('pickup_time_unavailable')
        self.click(UPDATE)
        self.poll(lambda row: not row['date'] and accepted_label(row, instant))
        self.last_context = {
            'kind': 'scheduled',
            'token': actual_token,
            'accepted_at': instant.isoformat(),
            'requested_token': token,
            'snapped': actual_token != token,
        }
        verify_native(self.state(), identity, kind='scheduled', token=actual_token)
        return self.last_context

    def wait_for_native_cards(self, source_body, graph, *, expected_when):
        """Wait briefly for React to finish rendering switched-daypart cards before verifying."""
        last_error = None

        def cards_ready(row):
            nonlocal last_error
            if not isinstance(row, dict) or row.get('when') != expected_when:
                return False
            try:
                verify_native_cards(source_body, graph, row.get('cards') or [])
                return True
            except ChowNowError as exc:
                last_error = exc
                return False

        result = poll_until(self.state, ready=cards_ready, timeout_s=READY_SECONDS, poll_s=.35)
        if not result.ready:
            if last_error is not None:
                raise last_error
            raise ChowNowError('pickup_time_mismatch', 'changed during card verification')
        return result.value
