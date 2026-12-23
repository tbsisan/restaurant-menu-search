"""Owner's public ordering controls and location-scoped source acquisition."""
from __future__ import annotations

from datetime import date, datetime
import json
from pathlib import Path
import re
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import requests

from menu_browser_interactions import PAGE_CHALLENGE_TIMEOUT_S, dismiss_blockers, poll_until, wait_for_page_challenge
from owner_contract import OwnerError, host_key, instant, normalized_address, storefront_url
from owner_menu_data import choose_location, location_listing, unpack

SCRIPT_DIR = Path(__file__).parent
SOURCE_JS = (SCRIPT_DIR / 'owner_menu_source.js').read_text()
STATE_JS = (SCRIPT_DIR / 'owner_native_state.js').read_text()
UI_TIMEOUT = 20
UI_POLL = 0.4
BOT_CHECK_WAIT = PAGE_CHALLENGE_TIMEOUT_S  # Same limit as DoorDash and Toast.
TIME_PATTERN = r'\b(\d{1,2})(?::(\d{2}))?\s*(AM|PM)\b'


def entry_url(value):
    source = urlsplit(storefront_url(value))
    return urlunsplit(('https', source.hostname, '/menu', 'dialogState=orderDetails', ''))


def dialog(state):
    return state.get('dialog') or {}


def button(state, *labels):
    return next((row for row in dialog(state).get('buttons', [])
                 if not row['disabled'] and row['label'] in labels), None)


def selector(role, label):
    return f'role={role}[name={json.dumps(label, ensure_ascii=False)}]'


def time_parts(value):
    parsed = re.search(TIME_PATTERN, value, re.I)
    if not parsed:
        return None
    hour, minute, marker = parsed.groups()
    hour, minute = int(hour), int(minute or 0)
    if not (1 <= hour <= 12 and 0 <= minute < 60):
        return None
    return hour % 12 + (12 if marker.upper() == 'PM' else 0), minute


def day_in_label(value, reference):
    found = re.search(r'\b([A-Z][a-z]{2})\s+(\d{1,2})\b', value)
    if not found:
        return None
    month = datetime.strptime(found[1], '%b').month
    candidates = []
    for year in (reference.year, reference.year + 1):
        try:
            candidates.append(date(year, month, int(found[2])))
        except ValueError:
            continue
    return next((item for item in candidates if item >= reference), None)


def header_day(value, today):
    if re.search(r'\btoday\b', value, re.I):
        return today
    if re.search(r'\btomorrow\b', value, re.I):
        return date.fromordinal(today.toordinal() + 1)
    return day_in_label(value, today)


def asap_in_header(state):
    return any(
        not row['disabled'] and re.fullmatch(r'Pickup time: ASAP(?: \(\d+(?:[–-]\d+)? min\))?', row['label'])
        for row in state.get('pickupButtons', [])
    )


def header_has_address(state, address):
    expected = normalized_address(address)
    return any(
        normalized_address(row['label'].removeprefix('Pickup from ')) == expected
        or normalized_address(row['text']) == expected
        for row in state.get('pickupButtons', [])
    )


class OwnerBrowser:
    def __init__(self, client, tab, target_url):
        self.client, self.tab, self.target_url = client, tab, target_url
        self.last_state = None
        self.last_source = None
        self.bot_check_wait_s = None

    def read(self):
        state = self.client.evaluate(self.tab, STATE_JS, timeout=25)
        if host_key(state['documentUrl']) != host_key(self.target_url):
            raise OwnerError('identity_mismatch', 'unverified storefront redirect')
        self.last_state = state
        return state

    def source(self):
        self.last_source = self.client.evaluate(self.tab, SOURCE_JS, timeout=30)
        return self.last_source

    def await_state(self, predicate, error):
        result = poll_until(self.read, ready=predicate, timeout_s=UI_TIMEOUT, poll_s=UI_POLL)
        if not result.ready:
            raise OwnerError(error)
        return result.value

    def click(self, role, label):
        self.client.click(self.tab, selector(role, label))

    def clear_known_blocker(self, state):
        heading = dialog(state).get('heading', '').casefold()
        if 'cookie' not in heading and 'privacy preferences' not in heading:
            return None
        found = button(state, 'Accept all', 'Accept All', 'Allow all', 'OK')
        return {'kind': 'cookie_notice', 'selector': selector('button', found['label'])} if found else None

    def prepare(self, *, address, city, location_id=None, pickup_at=None):
        first = self.await_state(lambda x: x['menuIsland'] or x.get('botCheck'), 'unsupported_storefront')
        if first.get('botCheck'):
            # Cloudflare's automatic check may clear by itself. Never interact with it or reload.
            waited = wait_for_page_challenge(self.read, lambda x: x.get('botCheck'), first, provider='Owner',
                                             timeout_s=BOT_CHECK_WAIT)
            self.bot_check_wait_s = round(waited.elapsed_s, 1)
            if not waited.ready:
                raise OwnerError('bot_check')
        state = self.await_state(lambda x: x['menuIsland'], 'unsupported_storefront')
        if self.clear_known_blocker(state):
            dismiss_blockers(self.client, self.tab, lambda: self.clear_known_blocker(self.read()))
        _, brand, _ = unpack(self.source())
        locations = location_listing(brand)
        location = choose_location(locations, address=address, city=city, location_id=location_id)
        if not location['pickup_enabled']:
            raise OwnerError('unsupported_order_mode', 'selected location has no native pickup')
        street = location['street_address']
        if pickup_at == 'asap':
            return self.confirm_asap(location)

        def picker_control(value):
            return next((row['label'] for row in value['pickupButtons'] if not row['disabled']
                         and row['label'].startswith(('Pickup location', 'Pickup from '))), None)

        state = self.await_state(lambda x: dialog(x).get('heading') == 'Order details'
                                 or (not x['dialog'] and picker_control(x)), 'pickup_picker_unavailable')
        if not state['dialog']:
            try:
                self.click('button', picker_control(state))
            except requests.HTTPError as error:
                if error.response is None or error.response.status_code not in (502, 504):
                    raise
                if dialog(self.read()).get('heading') != 'Order details':
                    raise
            state = self.await_state(lambda x: dialog(x).get('heading') == 'Order details', 'pickup_picker_unavailable')
        if not state['pickupSelected']:
            self.click('tab', 'Pickup')
            state = self.await_state(lambda x: x['pickupSelected'], 'unverified_pickup')
        location_button = 'Order from ' + location['name']
        if button(state, location_button):
            self.click('button', location_button)
        elif not (header_has_address(state, street) or street in dialog(state).get('text', '')):
            change = next((row for row in dialog(state)['buttons']
                           if row['label'].startswith('Change selected location,') and not row['disabled']), None)
            if change is None:
                raise OwnerError('identity_mismatch', 'pickup picker did not expose selected address')
            self.click('button', change['label'])
            self.await_state(lambda x: button(x, location_button), 'identity_mismatch')
            self.click('button', location_button)

        def location_ready(value):
            native_text = dialog(value).get('text', '')
            return (value['pickupSelected'] and street in native_text and bool(
                button(value, 'Schedule pickup', 'Order pickup', 'Continue', 'Start pickup order')))
        state = self.await_state(location_ready, 'pickup_controls_unavailable')

        if (action := button(state, 'Schedule pickup')) is not None:
            try:
                self.click('button', action['label'])
            except requests.HTTPError as error:
                if error.response is None or error.response.status_code not in (502, 504):
                    raise
                # The action can trigger an actual page navigation during the native click.
                # Prove the new state before deciding it was a recoverable transport error.
                try:
                    state = self.await_state(lambda x: dialog(x).get('heading') == 'Order time',
                                             'pickup_schedule_unavailable')
                except OwnerError:
                    raise error from None
        else:
            self.click('button', button(state, 'Order pickup', 'Continue', 'Start pickup order')['label'])
            state = self.await_state(lambda x: dialog(x).get('heading') == 'Order time' or (
                not x['dialog'] and header_has_address(x, street)), 'unverified_pickup')
            if not state['dialog']:
                time_control = next((row['label'] for row in state['pickupButtons']
                                     if row['label'].startswith('Pickup time') and not row['disabled']), None)
                if time_control is None:
                    raise OwnerError('pickup_time_control_unavailable')
                self.click('button', time_control)

        state = self.await_state(lambda x: dialog(x).get('heading') == 'Order time' and bool(dialog(x)['radios']),
                                 'pickup_schedule_unavailable')
        accepted, final = self.schedule(location, state, pickup_at)
        return location, {
            'mode': 'pickup', 'kind': 'scheduled', 'accepted_at': accepted.isoformat(),
            'location_id': location['location_id'], 'street_address': street,
        }, final

    def confirm_asap(self, location):
        target = urlsplit(storefront_url(self.target_url))
        route = '/menu/' + location['slug'] + '/'
        url = urlunsplit(('https', target.hostname, route, '', ''))
        self.client._post(f'/tabs/{self.tab}/navigate', {'url': url})
        street = location['street_address']
        final = self.await_state(lambda state: state['pickupSelected'] and not state['dialog']
                                 and header_has_address(state, street) and asap_in_header(state),
                                 'asap_unavailable')
        return location, {
            'mode': 'pickup', 'kind': 'asap', 'accepted_at': None, 'currently_available': True,
            'location_id': location['location_id'], 'street_address': street,
        }, final

    def schedule(self, location, state, pickup_at):
        zone = ZoneInfo(location['timezone'])
        today = datetime.now(zone).date()
        expected = instant(pickup_at).astimezone(zone) if pickup_at else None
        days = [(day_in_label(row['label'], today), row) for row in dialog(state)['buttons'] if not row['disabled']]
        if expected:
            own_day = next((row for day, row in days if day == expected.date()), None)
            if own_day is None:
                raise OwnerError('pickup_time_unavailable', 'requested date not offered in native control')
            current = next((row for day, row in days if row['selected'] in ('true', 'active', 'checked', 'on')), None)
            if own_day != current and not (current is None and expected.date() == today):
                self.client.click(self.tab, '[role=dialog] button[aria-label=' + json.dumps(own_day['label']) + ']')
                state = self.await_state(lambda x: any(row['label'] == own_day['label']
                    and row['selected'] in ('true', 'active', 'checked', 'on') for row in dialog(x).get('buttons', []))
                    and bool(dialog(x)['radios']), 'pickup_time_unavailable')
        times = [row for row in dialog(state)['radios'] if not row['disabled'] and time_parts(row['label'])]
        if expected:
            chosen = next((row for row in times if time_parts(row['label']) == (expected.hour, expected.minute)), None)
            if chosen is None:
                raise OwnerError('pickup_time_unavailable', 'requested slot not offered in native control')
            if not chosen['selected']:
                # The native radio can be visually hidden under its label.
                self.client.click(self.tab, '[role=dialog] >> text=' + json.dumps(chosen['label']))
                state = self.await_state(lambda x: any(row['label'] == chosen['label'] and row['selected']
                    for row in dialog(x).get('radios', [])), 'unverified_pickup')
            chosen_day = expected.date()
        else:
            chosen = next((row for row in times if row['selected']), None)
            if chosen is None:
                raise OwnerError('unverified_pickup', 'no default radio time selected')
            chosen_day = next((day for day, row in days if day and row['selected'] in ('true', 'active', 'checked', 'on')), today)

        hour, minute = time_parts(chosen['label'])
        accepted = datetime.combine(chosen_day, datetime.min.time(), tzinfo=zone).replace(hour=hour, minute=minute)
        if expected and accepted != expected:
            raise OwnerError('pickup_time_mismatch')
        if button(state, 'Schedule order') is None:
            raise OwnerError('unverified_pickup', 'schedule confirmation unavailable')
        self.click('button', 'Schedule order')
        street = location['street_address']

        def accepted_header(value):
            scoped_heading = any(normalized_address(title.removesuffix(' Menu')) in {
                normalized_address(location['name']), normalized_address(location['full_display_name'] or ''),
            } for title in value['headings'])
            return (value['pickupSelected'] and not value['dialog']
                    and (header_has_address(value, street) or scoped_heading)
                    and any(time_parts(label) == (hour, minute) and header_day(label, today) == chosen_day
                            for row in value['pickupButtons'] for label in (row['label'], row['text'])))

        final = self.await_state(accepted_header, 'unverified_pickup')
        return accepted, final
