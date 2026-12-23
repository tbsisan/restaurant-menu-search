"""Verified native pickup and allowlisted Heartland source observations."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from heartland_menu_data import HeartlandError, cents, check_address, parse_setup, select_group, stock_rows, verify_identity
from menu_browser_interactions import poll_until

NATIVE = Path(__file__).with_name('heartland_native_state.js').read_text()
SETUP = Path(__file__).with_name('heartland_setup_source.js').read_text()
WATCH_STOCK = Path(__file__).with_name('heartland_stock_observer.js').read_text()
HEADER = '[data-hr-id="carryout-order-btn"][aria-label^="Pickup -"]'
START = '[role="dialog"] [data-hr-id="start-order-button"]'
READY_SECONDS = 15
POLL_SECONDS = .35


def aware(value):
    try:
        instant = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise HeartlandError('pickup_time_unverified', 'invalid time') from None
    if instant.utcoffset() is None:
        raise HeartlandError('pickup_time_unverified', 'time requires offset')
    return instant


def pickup_context(state, requested, zone):
    if state['start'] or state['mode'] != '1' or not state['when'] or state['timezone'] != zone:
        raise HeartlandError('pickup_unverified')
    if re.fullmatch(r'ASAP|As soon as possible', state['when'], re.I):
        if requested not in (None, 'asap'):
            raise HeartlandError('pickup_time_mismatch', 'native ASAP')
        return {'mode': 'pickup', 'kind': 'asap', 'requested': requested, 'accepted_at': None}
    match = re.fullmatch(r'(Today|Tomorrow) at (\d{1,2}:\d{2} [AP]M)', state['when'])
    if not match:
        raise HeartlandError('pickup_time_unverified', 'unsupported native time label')
    day, native_time = match.groups()
    local = aware(state['observed_at']).astimezone(ZoneInfo(zone))
    date = local.date() + timedelta(days=day == 'Tomorrow')
    accepted = datetime.combine(date, datetime.strptime(native_time, '%I:%M %p').time(), local.tzinfo)
    if accepted.utcoffset() != accepted.replace(fold=1).utcoffset():
        raise HeartlandError('pickup_time_unverified', 'ambiguous time')
    if requested == 'asap' or requested is not None and aware(requested) != accepted:
        raise HeartlandError('pickup_time_mismatch', 'native time differs from request')
    return {'mode': 'pickup', 'kind': 'scheduled', 'requested': requested, 'accepted_at': accepted.isoformat()}


def published_price(text):
    if not re.fullmatch(r'\$\d+\.\d{2}', text):
        return None
    return cents(text[1:])


def group_evidence(graph, native):
    group_id = select_group(graph['groups'], native['categories'])
    if native['selected_group'] != group_id:
        raise HeartlandError('served_menu_unverified', 'selected source group differs')
    group = graph['groups'][group_id]
    by_section = {row['category_id']: row for row in group['categories']}
    confirmed = {}
    for card in native['cards']:
        section = by_section.get(card['section_id'])
        if card['group_id'] != group_id or section is None:
            raise HeartlandError('served_menu_unverified', 'visible card group differs')
        price = published_price(card['price'])
        size_label = card['size'].removeprefix('for ')
        choices = []
        for item_id in section['item_ids']:
            item = graph['items'].get(item_id)
            if item is None or item['name'] != card['name']:
                continue
            amounts = ([row['absolute_price_cents'] for row in item['sizes'] if row['name'] == size_label]
                       if item['sizes'] else [item['base_price_cents']])
            if price in amounts:
                choices.append(item_id)
        if len(choices) == 1:
            confirmed[choices[0]] = card
    if not confirmed:
        raise HeartlandError('served_menu_unverified', 'no unique native item prices matched')
    return group_id, confirmed


class HeartlandBrowser:
    def __init__(self, client, tab):
        self.client, self.tab = client, tab

    def state(self):
        return self.client.evaluate(self.tab, NATIVE, timeout=20)

    def page_projection(self, expression):
        # This site uses the page realm for its initialized app state. On
        # Firefox REST evaluates from a separate realm. Transfer only a
        # purpose-built read projection through a temporary DOM attribute.
        payload = "(function(){const e=document.documentElement;try{e.setAttribute('data-heartland-menu-capture',JSON.stringify(" + expression + "));}catch{e.setAttribute('data-heartland-menu-capture','null');}})();"
        script = f"""(() => {{
          const key='data-heartland-menu-capture';
          const root=document.documentElement;
          const node=document.createElement('script');
          node.textContent={json.dumps(payload)};
          try {{
            document.head.append(node);
            const data=root.getAttribute(key);
            return data ? JSON.parse(data) : null;
          }} finally {{ node.remove(); root.removeAttribute(key); }}
        }})()"""
        return self.client.evaluate(self.tab, script, timeout=35)

    def wait(self, read, ready, failure):
        result = poll_until(read, ready=ready, timeout_s=READY_SECONDS, poll_s=POLL_SECONDS)
        if not result.ready:
            raise HeartlandError(failure)
        return result.value

    def acquire(self, expected, *, street, city, zone, requested):
        initial = self.wait(self.state, lambda x: x['categories'] and x['address'], 'native_hydration_timeout')
        check_address(initial, street, city)
        if not initial['genius'] or initial['url'] != expected['url']:
            raise HeartlandError('identity_mismatch', 'unexpected storefront')
        if self.page_projection(WATCH_STOCK) is not True:
            raise HeartlandError('unsupported_storefront', 'stock observation unavailable')
        revision = self.page_projection('window.__heartlandMenuEvidence.revision')
        if not initial['start']:
            self.client.click(self.tab, HEADER)
            initial = self.wait(self.state, lambda x: x['start'], 'pickup_unverified')
        if not initial['can_pickup']:
            raise HeartlandError('pickup_unavailable')
        self.client.click(self.tab, START)
        ready = self.wait(self.state, lambda x: not x['start'] and x['mode'] == '1', 'pickup_unverified')
        context = pickup_context(ready, requested, zone)
        self.wait(lambda: self.page_projection('window.__heartlandMenuEvidence.stock?.revision || 0'),
                  lambda value: isinstance(value, int) and value > revision, 'source_unavailable')
        packets = self.page_projection(SETUP)
        if not packets:
            raise HeartlandError('unsupported_setup_schema', 'initialized graph unavailable')
        graph = parse_setup(packets['setup'])
        stock_rows(packets['stock_packet']['source'])
        identity = verify_identity(expected, graph['location'], ready)
        if identity['location_id'] != ready['location_id']:
            raise HeartlandError('identity_mismatch', 'source/native location ID')
        group_id, matched = group_evidence(graph, ready)
        final = self.state()
        if (pickup_context(final, requested, zone) != context
                or final['location_id'] != identity['location_id']
                or final['selected_group'] != group_id or final['categories'] != ready['categories']):
            raise HeartlandError('served_menu_unverified', 'native context changed during capture')
        start = datetime.fromisoformat(ready['observed_at']).astimezone(timezone.utc)
        stock_time = aware(packets['stock_packet']['finished_at'])
        if stock_time > aware(final['observed_at']) or stock_time < start - timedelta(seconds=READY_SECONDS):
            raise HeartlandError('stock_context_unverified')
        return packets, identity, context, group_id, matched, final

    def validate_sample(self, graph, matched, preferred=None, *, sold_out=()):
        candidates = [item_id for item_id, card in matched.items() if not card['disabled']]
        if preferred:
            candidates = [item_id for item_id in candidates if graph['items'][item_id]['name'] == preferred]
        if not candidates:
            raise HeartlandError('sample_unverified', 'matching native card unavailable')
        item_id = candidates[0]
        item, card = graph['items'][item_id], matched[item_id]
        selector = ('button.menu-item-card[data-menu-section-id=' + json.dumps(card['section_id'])
                    + '][aria-label=' + json.dumps(item['name'], ensure_ascii=False) + ']')
        self.client.click(self.tab, selector)
        state = self.wait(self.state, lambda row: row['dialog'].startswith(item['name'] + '\n')
                          and ('Add to Order ' + card['price']) in ' '.join(row['dialog'].split()),
                          'sample_unverified')
        dialog = state['dialog']
        verify_sample_detail(item, card, dialog, sold_out=sold_out)
        return {'item_id': item_id, 'card': card, 'detail_text': dialog}


def verify_sample_detail(item, card, dialog, *, sold_out=()):
    words = ' '.join(dialog.split())
    if not dialog.startswith(item['name'] + '\n') or ('Add to Order ' + card['price']) not in words:
        raise HeartlandError('sample_unverified', 'native detail price differs')
    lines = [line.strip() for line in dialog.replace('−', '-').splitlines() if line.strip()]
    for variant in item['sizes']:
        if variant['name'] not in lines:
            raise HeartlandError('sample_unverified', 'native variant missing from detail')
    for group in item['option_groups']:
        for choice in group['choices']:
            price = choice['price_delta_cents']
            name = choice['name']
            if name not in lines:
                raise HeartlandError('sample_unverified', 'native choice missing from detail')
            if choice['option_id'] in sold_out:
                if not any(left == name and right == 'Out of stock' for left, right in zip(lines, lines[1:])):
                    raise HeartlandError('sample_unverified', 'native choice stock differs')
                continue
            if price:
                amount = ('+' if price > 0 else '-') + f'${abs(price) / 100:.2f}'
                if not any(left == name and right == amount for left, right in zip(lines, lines[1:])):
                    raise HeartlandError('sample_unverified', 'native modifier price differs')
