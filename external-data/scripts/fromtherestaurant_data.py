"""Offline parsing for the observed FOX Ordering menu and item documents."""
from decimal import Decimal
import re
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup

from fromtherestaurant_contract import FoxError, detail_url, iid, route, verify_identity

MONEY = re.compile(r'\$\s*(\d+(?:,\d{3})*\.\d{2})')
INTEGER = re.compile(r'-?\d+')


def words(value):
    return ' '.join(value.split())


def node_text(node):
    return words(node.get_text(' ', strip=True)) if node else ''


def cents(text):
    match = MONEY.fullmatch(text)
    if not match:
        raise FoxError('unverified_price', text)
    return int(Decimal(match[1].replace(',', '')) * 100)


def integer(value, code):
    if not isinstance(value, str) or not INTEGER.fullmatch(value):
        raise FoxError(code)
    return int(value)


def document(markup):
    page = BeautifulSoup(markup, 'html.parser')
    title = node_text(page.title)
    if re.search(r'\b(?:sign[ -]?in|log[ -]?in)\b', title, re.I):
        raise FoxError('sign_in_required')
    if re.search(r'\b(?:unavailable|not found)\b', title, re.I):
        raise FoxError('unavailable_document')
    address = page.select_one('address:has(#foxBusinessName)')
    if not address or not page.select_one('a[href="https://foxordering.com"]'):
        raise FoxError('unsupported_fox_document')
    location = address.find_all('span', recursive=False)[1:2]
    fields = list(location[0].stripped_strings) if location else []
    match = re.fullmatch(r'(.+?)\s+[A-Z]{2}\s+(\d{5})(?:-\d{4})?', words(fields[1])) if len(fields) == 2 else None
    if not match:
        raise FoxError('unverified_document_address')
    identity = {'name': node_text(address.select_one('#foxBusinessName')),
                'street': words(fields[0]), 'city': match[1], 'postal_code': match[2]}
    return page, identity


def catalog(markup, final_url, target):
    page, identity = document(markup)
    verify_identity(target, final_url, identity)
    categories, items = {}, {}
    observed_forms = set()
    for heading in page.select('main .menu_toggle[id^="cat_"][aria-controls]'):
        category_id = heading['id']
        if category_id in categories:
            raise FoxError('duplicate_category_id')
        title = heading.select_one('h3')
        count = heading.select_one('.items-in-category-qty')
        panel = page.find(id=heading['aria-controls'], class_='menu-expand')
        if not title or count is None or panel is None:
            raise FoxError('incomplete_catalog')
        expected_count = integer(node_text(count), 'incomplete_catalog')
        label = words(' '.join(s for s in title.stripped_strings if s != node_text(count)))
        member_ids = []
        for form in panel.select('form:has(input[name=iid])'):
            observed_forms.add(id(form))
            hidden = form.select('input[name=iid]')
            if len(hidden) != 1:
                raise FoxError('invalid_item_id')
            item_id = iid(hidden[0].get('value'))
            detail = detail_url(final_url, form.get('action', ''), item_id, form.get('method', 'GET'))
            price = form.select_one('h4 .price')
            title = form.select_one('h4')
            name = words(' '.join(s for s in title.stripped_strings if s != node_text(price))) if title else ''
            if not name:
                raise FoxError('invalid_catalog_item')
            button = form.select_one('button')
            if button is None:
                raise FoxError('invalid_catalog_item')
            row = {'item_id': item_id, 'name': name, 'description': node_text(form.select_one('p')),
                   'price_cents': cents(node_text(price)), 'detail_url': detail,
                   'availability': 'disabled' if button.has_attr('disabled') else 'listed'}
            if item_id in items and any(items[item_id][key] != value for key, value in row.items()):
                raise FoxError('conflicting_catalog_item', item_id)
            if item_id not in items:
                items[item_id] = {**row, 'category_ids': []}
            if item_id not in member_ids:
                member_ids.append(item_id)
                items[item_id]['category_ids'].append(category_id)
        if len(member_ids) != expected_count:
            raise FoxError('category_count_mismatch', category_id)
        categories[category_id] = {'name': label, 'item_ids': member_ids}
    if not items or any(form.select_one('input[name=iid]').get('value') and id(form) not in observed_forms
                        for form in page.select('main form:has(input[name=iid])')):
        raise FoxError('incomplete_catalog')
    return {'identity': identity, 'source_url': final_url, 'categories': categories, 'items': items,
            'declared_business_hours': node_text(page.select_one('.hours'))}


def _choices(form):
    groups = {}
    controls = form.select('input[name^="o_"], select[name^="o_"]')
    for control in controls:
        group_id = control['name']
        kind = control.get('type')
        trigger = form.select_one(f'[data-target="#option_{group_id[2:]}"]') if re.fullmatch(r'o_\d+', group_id) else None
        row = control.find_parent(class_='optionItemContainer')
        if not trigger or not row or kind not in ('radio', 'checkbox'):
            raise FoxError('unsupported_option_structure')
        title = row.find_previous_sibling(class_='blowoutOptionTitle')
        if not title:
            raise FoxError('unsupported_option_structure')
        choice_name = node_text(title)
        choice_id = iid(control.get('value'))
        price = integer(control.get('data-static-price'), 'unverified_option_price')
        group_name = node_text(trigger.select_one('h3'))
        hint = trigger.get('aria-label', '')
        required = hint.casefold().startswith('required modifier group')
        if not group_name or not choice_name or not (required or hint.casefold().startswith('optional modifier group')):
            raise FoxError('unverified_option_group')
        minimum = 0 if not required else (1 if kind == 'radio' else None)
        maximum = 1 if kind == 'radio' else None
        stated_minimum = re.search(r'(?:at least|please select)\s+(\d+)', hint, re.I)
        stated_maximum = re.search(r'(?:up to|at most)\s+(\d+)', hint, re.I)
        if stated_minimum and required:
            minimum = int(stated_minimum[1])
        if stated_maximum:
            maximum = int(stated_maximum[1])
        limit = trigger.get('data_checkbox_limit')
        if kind == 'checkbox' and limit not in (None, '0'):
            explicit_limit = integer(limit, 'unverified_option_group')
            if explicit_limit <= 0 or (maximum is not None and maximum != explicit_limit):
                raise FoxError('conflicting_selection_rule')
            maximum = explicit_limit
        if minimum is not None and maximum is not None and minimum > maximum:
            raise FoxError('conflicting_selection_rule')
        definition = {'group_id': group_id, 'name': group_name, 'control': kind,
                      'required': required, 'min_select': minimum, 'max_select': maximum,
                      'source_rule': hint, 'source_checkbox_limit': limit}
        if group_id not in groups:
            groups[group_id] = {**definition, 'choices': {}}
        group = groups[group_id]
        if any(group[key] != value for key, value in definition.items()):
            raise FoxError('conflicting_selection_rule')
        parent = title.find_parent(attrs={'data-sub-mod': True})
        dependency = {'group_id': parent.get('data-sub-mod'), 'choice_id': parent.get('data-sub-mod-opt')} if parent else None
        if dependency == {'group_id': 'o_0', 'choice_id': '0'}:
            dependency = None
        choice = {'choice_id': choice_id, 'name': choice_name, 'price_delta_cents': price,
                  'default': control.has_attr('checked'), 'available': not control.has_attr('disabled'),
                  'dependency': dependency}
        previous = group['choices'].setdefault(choice_id, choice)
        if previous != choice:
            raise FoxError('conflicting_modifier_choice', choice_id)
    return [{**group, 'choices': list(group['choices'].values())} for group in groups.values()]


def detail(markup, final_url, target, item):
    page, identity = document(markup)
    item_id = item['item_id']
    verify_identity(target, final_url, identity, item_id=item_id)
    heading = page.select_one('main h2.item-name')
    form = heading.find_parent('form') if heading else None
    if (form is None or form.get('method', '').lower() != 'post'
            or not form.select_one('[aria-label="Menu item"]') or not form.select_one('.addToCart')
            or not form.select_one('input[type=hidden][name=op][value=fire]')):
        raise FoxError('unsupported_item_document')
    merchant = route(target.url, kind='menu')[0]
    attrs = urlsplit(urljoin(final_url, form.get('action', '')))
    if (attrs.hostname != urlsplit(final_url).hostname or attrs.scheme != 'https'
            or attrs.username or attrs.password or attrs.port not in (None, 443)
            or attrs.path != f'/{merchant}/item/' or parse_qs(attrs.query) != {'iid': [item_id]}):
        raise FoxError('item_document_mismatch')
    total = form.select_one('.price .total[data-static-total]')
    if total is None:
        raise FoxError('unverified_price')
    base_price = integer(total['data-static-total'], 'unverified_price')
    if node_text(heading) != item['name'] or base_price != item['price_cents']:
        raise FoxError('item_document_mismatch')
    groups = _choices(form)
    expected_groups = {group['group_id'] for group in groups}
    observed_groups = {'o_' + trigger['data-target'].removeprefix('#option_')
                       for trigger in form.select('[data-target^="#option_"]')}
    unknown_control = form.select_one('input[name]:not([type=hidden]):not([name^="o_"]), '
                                      'select:not([name^="o_"])')
    if expected_groups != observed_groups or unknown_control or (not groups and form.select_one('.optionTotal')):
        raise FoxError('incomplete_item_options')
    option_status = 'unverified' if any(choice['dependency'] for g in groups for choice in g['choices']) else 'verified'
    if any(g['min_select'] is None or g['max_select'] is None for g in groups):
        option_status = 'unverified'
    return {'item_id': item_id, 'source_url': final_url, 'name': node_text(heading),
            'price_cents': base_price, 'option_status': option_status, 'option_groups': groups}
