"""Offline Menufy catalog/WebsiteItem extraction. No I/O or live context claims.

Source parsing does not authenticate a restaurant, fulfillment, request envelope,
capture freshness or completion. Browser readers and receipt validators own that.
"""
from __future__ import annotations

import copy
from datetime import datetime
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
import json
import re
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from menufy_contract import (CAPTURE_SCHEMA_VERSION, SOURCE_SCHEMA, ITEM_FLAGS,
                             SECTION_FLAGS, MenufyContractError, canonical_url,
                             require_supported, require_task_coverage, stable_id,
                             validate_identity)


class MenufyDataError(MenufyContractError):
    """Stable codes only; never echo bodies, keys, cookies or source URLs."""


def _fields(row, allowed, required):
    if not isinstance(row, dict) or not set(required) <= row.keys():
        raise MenufyDataError('missing_source_fields')
    if row.keys() - set(allowed):
        raise MenufyDataError('unsupported_source_fields')


def _pairs(rows):
    result = {}
    for key, value in rows:
        if key in result:
            raise ValueError('duplicate key')
        result[key] = value
    return result


def _constant(_):
    raise ValueError('non-finite number')


def _json(value):
    try:
        if isinstance(value, (str, bytes)):
            value = json.loads(value, object_pairs_hook=_pairs, parse_constant=_constant)
        # Also reject non-finite values in decoded objects or overflowed JSON floats.
        json.dumps(value, allow_nan=False)
        return copy.deepcopy(value)
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise MenufyDataError('malformed_json') from None


def _id(value):
    return stable_id(str(value) if type(value) is int else value)


def _text(value, *, empty=False):
    if not isinstance(value, str) or not empty and not value.strip():
        raise MenufyDataError('invalid_source_text')
    return value


def _clean(value):
    return ' '.join(_text(value).split())


def _integer(value, *, minimum=0):
    if type(value) is not int or minimum is not None and value < minimum:
        raise MenufyDataError('invalid_source_integer')
    return value


def _html_integer(value, *, minimum=0):
    if not isinstance(value, str) or not re.fullmatch(r'0|[1-9][0-9]*', value):
        raise MenufyDataError('invalid_source_integer')
    return _integer(int(value), minimum=minimum)


def _flag(value):
    if type(value) is not bool:
        raise MenufyDataError('invalid_source_flag')
    return value


def cents(value, *, html=False):
    """Exact decimal USD conversion; never round away malformed source charges."""
    if html:
        if not isinstance(value, str) or not re.fullmatch(r'\d+(?:\.\d{1,2})?', value):
            raise MenufyDataError('invalid_price')
    elif type(value) not in (int, float):
        raise MenufyDataError('invalid_price')
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0:
            raise ValueError('invalid amount')
        numerator, denominator = amount.as_integer_ratio()
        converted, remainder = divmod(numerator * 100, denominator)
        if remainder:
            raise ValueError('invalid precision')
        return converted
    except (ValueError, InvalidOperation, OverflowError):
        raise MenufyDataError('invalid_price') from None


_DAYS = ('Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday')
_HOUR_FIELDS = {'day', 'dayOfWeek', 'openDateTime', 'closeDateTime', 'openTime',
                'closeTime', 'isOpen24Hours', 'openTimeText', 'closeTimeText', 'dayShutOff'}


def _hours(value):
    """Validate the observed weekly format without computing native enforcement."""
    if not isinstance(value, dict) or value.keys() - set(_DAYS):
        raise MenufyDataError('unsupported_category_hours')
    for day, intervals in value.items():
        if not isinstance(intervals, list):
            raise MenufyDataError('unsupported_category_hours')
        for row in intervals:
            _fields(row, _HOUR_FIELDS, _HOUR_FIELDS)
            if type(row['day']) is not int or row['day'] != _DAYS.index(day) or row['dayOfWeek'] != day:
                raise MenufyDataError('category_day_mismatch')
            if _flag(row['isOpen24Hours']) and _flag(row['dayShutOff']):
                raise MenufyDataError('conflicting_category_hours')
            _flag(row['dayShutOff'])
            for prefix in ('open', 'close'):
                try:
                    clock = datetime.strptime(_text(row[prefix + 'Time']), '%I:%M %p').time()
                    instant = datetime.fromisoformat(_text(row[prefix + 'DateTime']))
                    if (instant.date().isoformat() != '1900-01-01' or instant.tzinfo is not None
                            or instant.time() != clock):
                        raise ValueError('unrecognized weekly time')
                except (TypeError, ValueError):
                    raise MenufyDataError('unsupported_category_hours') from None
                _text(row[prefix + 'TimeText'])
    return copy.deepcopy(value)


_CATEGORY_REQUIRED = {'id', 'name', 'description', 'sort', 'categoryType', 'hoursToPrepare',
                      'hours', 'items'} | SECTION_FLAGS
_CATEGORY_FIELDS = _CATEGORY_REQUIRED | {'imageId', 'imageLink'}
_ITEM_REQUIRED = {'id', 'name', 'description', 'sort', 'itemPrice', 'itemPriceHasUpgrades',
                  'itemQuantityAvailable', 'categoryId'} | ITEM_FLAGS
_ITEM_FIELDS = _ITEM_REQUIRED | {'imageId', 'imageLink', 'tags', 'tagTypes'}


def _metadata(row, keys):
    return {k: copy.deepcopy(row[k]) for k in keys if k in row}


def parse_catalog(payload, identity, *, requested_url=None, expected_location_id=None, currency='USD'):
    """Parse all served pairs, retaining hidden/closed entries and source rules.

    The body has no location/currency fields. Identity/currency are reader inputs,
    not discoveries from this body. The future worker must verify their evidence.
    """
    require_supported()
    if currency != 'USD':
        raise MenufyDataError('unsupported_currency')
    if not isinstance(identity, dict):
        raise MenufyDataError('invalid_identity')
    source_url = canonical_url(requested_url or identity.get('source_url'))
    validate_identity(identity, source_url, expected_location_id=expected_location_id)
    source = _json(payload)
    _fields(source, {'categories'}, {'categories'})
    if not isinstance(source['categories'], list) or not source['categories']:
        raise MenufyDataError('empty_catalog')
    sections, hidden_sections, rows, owners, memberships = [], [], [], {}, {}
    mode_exclusions = []
    category_ids = set()
    for category in source['categories']:
        _fields(category, _CATEGORY_FIELDS, _CATEGORY_REQUIRED)
        category_id = _id(category['id'])
        if category_id in category_ids:
            raise MenufyDataError('duplicate_category_id')
        category_ids.add(category_id)
        if type(category['categoryType']) is not int or category['categoryType'] not in (0, 1, 2, 3):
            raise MenufyDataError('unsupported_category_type')
        # Source MenuService constants: 0 both, 1 carryout, 2 delivery, 3 dine-in.
        # Raw evidence retains other modes; never publish their prices as pickup.
        if category['categoryType'] in (2, 3):
            mode_exclusions.append({'section_id':category_id,'name':_text(category['name']),
                'category_type':category['categoryType'],'reason':'outside_pickup_context'})
            continue
        _integer(category['sort'],minimum=None)
        preparation = category['hoursToPrepare']
        if type(preparation) not in (int, float) or preparation < 0:
            raise MenufyDataError('invalid_preparation_hours')
        flags = {k: _flag(category[k]) for k in sorted(SECTION_FLAGS)}
        eligible = flags['isActive'] and not flags['isDeleted']
        section = {'section_id': category_id, 'name': _text(category['name']).strip(),
                   'description': '' if category['description'] is None else _text(category['description'], empty=True),
                   'source_availability': flags, 'declared_hours': _hours(category['hours']),
                   'source_metadata': _metadata(category, ('sort', 'imageId', 'imageLink', 'categoryType', 'hoursToPrepare')),
                   'rendered_visibility': 'unknown', 'detail_eligible': eligible, 'item_ids': []}
        if not isinstance(category['items'], list):
            raise MenufyDataError('invalid_item_inventory')
        seen = set()
        for item in category['items']:
            _fields(item, _ITEM_FIELDS, _ITEM_REQUIRED)
            item_id = _id(item['id'])
            if item_id in seen:
                raise MenufyDataError('duplicate_item_category_pair')
            seen.add(item_id)
            child_category = item['categoryId']
            if type(child_category) is not int or child_category not in (0, int(category_id)):
                raise MenufyDataError('item_category_mismatch')
            _integer(item['sort'],minimum=None)
            item_flags = {k: _flag(item[k]) for k in sorted(ITEM_FLAGS)}
            quantity = item['itemQuantityAvailable']
            if quantity is not None:
                _integer(quantity)
            current = {'item_id': item_id, 'name': _text(item['name']).strip(),
                       'description': '' if item['description'] is None else _text(item['description'], empty=True),
                       'price_cents': cents(item['itemPrice']),
                       'has_upgrades': _flag(item['itemPriceHasUpgrades']),
                       'source_availability': item_flags, 'quantity_available': quantity}
            # Category-open state is pair-specific. Other shared item content
            # must agree; never let a later category silently overwrite a price.
            shared = {k: v for k, v in current.items() if k != 'source_availability'}
            shared['source_availability'] = {k: v for k, v in item_flags.items() if k != 'isItemCategoryOpen'}
            if item_id in owners and owners[item_id] != shared:
                raise MenufyDataError('conflicting_duplicate_item')
            owners[item_id] = shared
            memberships.setdefault(item_id, []).append(category_id)
            section['item_ids'].append(item_id)
            rows.append({**current, 'section_id': category_id, 'section': section['name'],
                         'source_category_id': child_category,
                         'source_metadata': _metadata(item, ('sort', 'imageId', 'imageLink', 'tags', 'tagTypes')),
                         'detail_eligible': eligible and item_flags['isActive'] and not item_flags['isDeleted'],
                         'rendered_visibility': 'unknown', 'option_capture_status': 'pending',
                         'option_groups': None, 'upsell_groups': None})
        (sections if eligible else hidden_sections).append(section)
    if not rows:
        raise MenufyDataError('empty_catalog')
    for row in rows:
        row['section_ids'] = list(memberships[row['item_id']])
    result = {'schema_version': CAPTURE_SCHEMA_VERSION, 'platform': 'menufy', 'source_schema': SOURCE_SCHEMA,
            'source_url': source_url, 'restaurant': copy.deepcopy(identity), 'currency': currency,
            'requested_order_mode': 'pickup', 'order_mode': None, 'order_mode_verified': False,
            'context': None, 'sections': sections, 'hidden_sections': hidden_sections, 'result': rows,
            'inventory': {'scope': 'served_catalog', 'categories': len(category_ids)-len(mode_exclusions),
                          'item_category_pairs': len(rows), 'unique_items': len(owners),
                          'eligible_pairs': sum(r['detail_eligible'] for r in rows),
                          'inventory_validated': False},
            'completion': {'batch_complete': False, 'menu_complete': False, 'restaurant_complete': False},
            'complete': False}
    if mode_exclusions:
        result['mode_exclusions'] = mode_exclusions
    return result


def _outside_hours(section, context, observed_at):
    """Explain absence using declared hours, never infer item retirement.

    Requested times are comparisons against declarations, not observations made
    at those times. Missing/ambiguous declarations cannot explain an absence.
    """
    if not context or not section['declared_hours']:
        return False
    try:
        token = context['schedule'].get('requested_for') if context['schedule']['kind']=='scheduled' else observed_at
        stamp = datetime.fromisoformat(token)
        if stamp.utcoffset() is None:
            return False
        local = stamp.astimezone(ZoneInfo(context['timezone']))
    except (KeyError,TypeError,ValueError):
        return False
    weekday = local.strftime('%A')
    intervals = section['declared_hours'].get(weekday)
    if not intervals:
        return False
    clock = local.hour*3600+local.minute*60+local.second
    for interval in intervals:
        if interval['dayShutOff']:
            continue
        if interval['isOpen24Hours']:
            return False
        start = datetime.fromisoformat(interval['openDateTime']).time()
        end = datetime.fromisoformat(interval['closeDateTime']).time()
        a,b = start.hour*3600+start.minute*60+start.second,end.hour*3600+end.minute*60+end.second
        # Overnight and zero-length declarations remain unverified here.
        if b<=a:
            return False
        if a<=clock<=b:
            return False
    return True


def validate_rendered(catalog, snapshot, *, context=None, observed_at=None):
    """Cross-check a native card snapshot; never promotes mode or completion."""
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get('sections'), list):
        raise MenufyDataError('invalid_rendered_snapshot')
    rows = {(r['section_id'], r['item_id']): r for r in catalog['result']}
    expected = {pair for pair, row in rows.items() if row['detail_eligible']}
    sections = {s['section_id']: s for s in catalog['sections']
                if any((s['section_id'], item_id) in expected for item_id in s['item_ids'])}
    seen_sections, seen_pairs = set(), set()
    for section in snapshot['sections']:
        if not isinstance(section, dict):
            raise MenufyDataError('invalid_rendered_snapshot')
        category_id = stable_id(section.get('section_id'))
        if category_id not in sections or category_id in seen_sections:
            raise MenufyDataError('rendered_category_mismatch')
        seen_sections.add(category_id)
        if section.get('name') != sections[category_id]['name'] or not isinstance(section.get('items'), list):
            raise MenufyDataError('rendered_category_mismatch')
        for card in section['items']:
            if not isinstance(card, dict):
                raise MenufyDataError('invalid_rendered_snapshot')
            item_id = stable_id(card.get('item_id'))
            pair = (category_id, item_id)
            if pair not in expected or pair in seen_pairs or card.get('section_id') != category_id:
                raise MenufyDataError('rendered_item_mismatch')
            seen_pairs.add(pair)
            row = rows[pair]
            description = card.get('description')
            if (description is not None and not isinstance(description, str)
                    or card.get('name') != row['name'] or (description or '') != row['description']
                    or type(card.get('price_cents')) is not int or card['price_cents'] != row['price_cents']
                    or type(card.get('has_upgrades')) is not bool or card['has_upgrades'] != row['has_upgrades']):
                raise MenufyDataError('rendered_item_mismatch')
    missing_sections = set(sections)-seen_sections
    explained = {s for s in missing_sections if _outside_hours(sections[s],context,observed_at)}
    missing_pairs = expected-seen_pairs
    if (not expected or not seen_pairs or missing_sections!=explained
            or any(pair[0] not in explained for pair in missing_pairs)):
        raise MenufyDataError('incomplete_rendered_inventory')
    result = {'scope': 'served_catalog', 'inventory_validated': True,
            'compared_categories': len(seen_sections), 'compared_pairs': len(seen_pairs),
            'restaurant_complete': False}
    if explained:
        result['not_rendered_categories'] = sorted(explained)
        result['absence_basis'] = 'outside_declared_hours_at_requested_time' if context['schedule']['kind']=='scheduled' else 'outside_declared_hours_at_observation'
    return result


class _Markup(HTMLParser):
    """Refuse silent HTML repair/truncation and duplicate source attributes."""
    VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta',
            'param', 'source', 'track', 'wbr'}

    def __init__(self):
        super().__init__()
        self.stack = []

    def handle_starttag(self, tag, attrs):
        names = [k for k, _ in attrs]
        if len(names) != len(set(names)):
            raise MenufyDataError('malformed_options_html')
        if tag not in self.VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.stack.pop()

    def handle_endtag(self, tag):
        if not self.stack or self.stack.pop() != tag:
            raise MenufyDataError('malformed_options_html')


def _one(nodes, code):
    if len(nodes) != 1:
        raise MenufyDataError(code)
    return nodes[0]


_CHOICE_FLAGS = {'default': 'data-default', 'hr_default': 'data-hrdefault', 'preference': 'data-pref',
                  'allow_modcredit': 'data-allow-modcredit', 'no_subcredit': 'data-no-subcredit'}
_FORM_DATA = {'data-is-new-item', 'data-price', 'data-url', 'data-base-price', 'data-hr-modcredit'}
_GROUP_DATA = {'data-error-id', 'data-min', 'data-max', 'data-name'}
_CHOICE_DATA = {'data-parent-id', 'data-price'} | set(_CHOICE_FLAGS.values())
_KNOWN_DATA = (_FORM_DATA | _GROUP_DATA | _CHOICE_DATA |
               {'data-free-balance', 'data-dismiss', 'data-refresh-cart-on-close', 'data-increment',
                'data-qty', 'data-val', 'data-val-number', 'data-val-required', 'data-val-maxlength', 'data-val-maxlength-max'})
_UPSELL_HEADINGS = {'Recommended Desserts', 'Recommended Sides And Apps'}


def _data(node, fields):
    observed = {k for k in node.attrs if k.startswith('data-')}
    if observed != fields:
        raise MenufyDataError('unsupported_option_attributes')


def _analytics(soup):
    matches = []
    for script in soup.select('script'):
        match = re.match(r'\s*_gaItem\s*=\s*', script.get_text())
        if not match or script.get('src'):
            raise MenufyDataError('unsupported_inline_option_logic')
        raw = script.get_text()[match.end():]
        try:
            value, end = json.JSONDecoder(object_pairs_hook=_pairs, parse_constant=_constant).raw_decode(raw)
            tail = re.sub(r'\s+', '', raw[end:])
            if tail not in (';', ';if(_gaItem!=null&&typeofgtag==="function"){gtag(\'event\',\'view_item\',_gaItem);}'):
                raise MenufyDataError('unsupported_inline_option_logic')
            matches.append(_json(value))
        except (ValueError, TypeError) as error:
            if isinstance(error, MenufyDataError):
                raise
            raise MenufyDataError('malformed_item_identity') from None
    return _one(matches, 'missing_item_identity')


def parse_size_choices(form):
    selects = form.select('#item-size select')
    if not selects:
        return [], None
    select = _one(selects,'unsupported_size_variant')
    if select.get('id')!='OrderItem_SizeId' or select.get('name')!='OrderItem.SizeId' or select.attrs.keys()-{'id','name','class'}:
        raise MenufyDataError('unsupported_size_variant')
    choices,seen,selected = [],set(),[]
    for option in select.find_all(recursive=False):
        if option.name!='option' or option.attrs.keys()-{'value','selected'}:
            raise MenufyDataError('unsupported_size_variant')
        key = option.get('value')
        if not isinstance(key,str) or not re.fullmatch(r'Size[1-9][0-9]*',key) or key in seen:
            raise MenufyDataError('invalid_size_id')
        seen.add(key)
        label = _clean(option.get_text(' ',strip=True))
        match = re.fullmatch(r'(.+) \(\$(\d+(?:,\d{3})*(?:\.\d{2})?)\)',label)
        if not match:
            raise MenufyDataError('unsupported_size_price')
        choice = {'size_id':key,'name':match[1],'price_cents':cents(match[2].replace(',',''),html=True),'price_kind':'absolute'}
        choices.append(choice)
        if option.has_attr('selected'):
            selected.append(choice)
    return choices,_one(selected,'unverified_selected_size')


def _choice(choice, group_id, choice_ids, handled, *, independent=False):
    _data(choice, _CHOICE_DATA-{'data-parent-id'} if independent else _CHOICE_DATA)
    dom_id = choice.get('id')
    choice_id = stable_id(dom_id.removeprefix('option-checkbox-') if independent and isinstance(dom_id,str) else dom_id)
    if independent and dom_id!='option-checkbox-'+choice_id:
        raise MenufyDataError('invalid_id')
    if choice_id in choice_ids:
        raise MenufyDataError('duplicate_choice_id')
    choice_ids.add(choice_id)
    parent=choice.find_parent(class_='item-option-multiselect')
    if (choice.get('type')!='checkbox' or choice.get('name')!=choice_id or choice.get('value')!='true'
            or not independent and (choice.get('data-parent-id')!=group_id or parent is None or parent.get('id')!=group_id)
            or choice.has_attr('required')):
        raise MenufyDataError('broken_choice_reference')
    flags = {key:choice.get(attribute) for key,attribute in _CHOICE_FLAGS.items()}
    if set(flags.values())!={'0'}:
        raise MenufyDataError('unsupported_default_or_credit_pricing')
    label_node = choice.find_parent('label')
    if label_node is None:
        raise MenufyDataError('missing_choice_label')
    label = _clean(_one(label_node.select(f'span[for="{dom_id}"]'),'broken_choice_label_reference').get_text(' ',strip=True))
    price = cents(choice.get('data-price'),html=True)
    annotation = re.search(r'\s+\+\$(\d+(?:,\d{3})*(?:\.\d{2})?)$',label)
    if price and annotation is None or annotation and cents(annotation[1].replace(',',''),html=True)!=price:
        raise MenufyDataError('choice_price_label_mismatch')
    display_name = label[:annotation.start()] if annotation else label
    _text(display_name)
    mirror = _one([n for n in label_node.select('input[type="hidden"]') if n.get('name')==choice_id],'broken_choice_mirror')
    if mirror.get('value')!='false':
        raise MenufyDataError('broken_choice_mirror')
    handled.update((id(choice),id(mirror)))
    return {'choice_id':choice_id,'name':display_name,'label':label,'price_cents':price,'price_kind':'additive',
            'initially_selected':False,'source_flags':flags}


def parse_options(html, item, section, *, location_id):
    """Parse observed fresh checkbox, optionless and size-state formats.

    A size-state parse is not proof that all variants have been captured.
    Receipt validation must combine every size state before accepting a detail.
    """
    location_id = stable_id(location_id)
    if not isinstance(item, dict) or not isinstance(section, dict):
        raise MenufyDataError('invalid_item')
    item_id, category_id = stable_id(item.get('item_id')), stable_id(section.get('section_id'))
    if (item.get('section_id') != category_id or category_id not in item.get('section_ids', [])
            or item_id not in section.get('item_ids', [])):
        raise MenufyDataError('item_category_mismatch')
    if not isinstance(html, str) or not html.strip():
        raise MenufyDataError('missing_options_html')
    guard = _Markup()
    guard.feed(html)
    guard.close()
    if guard.stack:
        raise MenufyDataError('malformed_options_html')
    soup = BeautifulSoup(html, 'html.parser')
    form = _one(soup.select('form'), 'missing_item_form')
    if form.get('id') != 'item-form':
        raise MenufyDataError('missing_item_form')
    _data(form, _FORM_DATA)
    route = form.get('data-url')
    expected = f'/WebsiteItem/{item_id}/{category_id}'
    task = {'location_id': location_id, 'item_id': item_id, 'section_id': category_id, 'item_route': expected}
    require_task_coverage(task, location_id=location_id, item_id=item_id, section_id=category_id, item_route=route)
    base = cents(form.get('data-base-price'), html=True)
    sizes,selected_size = parse_size_choices(form)
    current = cents(form.get('data-price'),html=True)
    if (base != item.get('price_cents') or current != (selected_size['price_cents'] if selected_size else base)
            or sizes and min(s['price_cents'] for s in sizes)!=base):
        raise MenufyDataError('item_price_mismatch')
    if form.get('data-is-new-item') != 'true' or form.get('data-hr-modcredit') != '0':
        raise MenufyDataError('unsupported_pricing_state')
    analytics = _analytics(soup)
    _fields(analytics, {'currency', 'value', 'items'}, {'currency', 'value', 'items'})
    if analytics['currency'] != 'USD':
        raise MenufyDataError('unsupported_currency')
    if cents(analytics['value']) != current:
        raise MenufyDataError('item_price_mismatch')
    if not isinstance(analytics['items'], list):
        raise MenufyDataError('missing_item_identity')
    identity = _one(analytics['items'], 'missing_item_identity')
    _fields(identity, {'item_id', 'item_name', 'item_list_id', 'item_list_name', 'item_category', 'item_variant', 'location_id'},
            {'item_id', 'item_name', 'item_list_id', 'item_list_name', 'item_category', 'item_variant', 'location_id'})
    if (_id(identity['item_id']) != item_id or _id(identity['item_list_id']) != category_id
            or _text(identity['item_name']).strip() != item['name'] or _text(identity['item_list_name']).strip() != section['name']
            or _text(identity['item_category']).strip() != section['name']):
        raise MenufyDataError('item_identity_mismatch')
    if identity['item_variant'] != (selected_size['name'] if selected_size else None):
        raise MenufyDataError('unsupported_size_variant')
    # Analytics location_id is a Google Place ID, not the Menufy numeric location.
    _text(identity['location_id'])
    nodes = form.select('[id]')
    ids = [n['id'] for n in nodes]
    if len(ids) != len(set(ids)):
        raise MenufyDataError('duplicate_option_id')
    for node in soup.find_all(True):
        if {k for k in node.attrs if k.startswith('data-')} - _KNOWN_DATA:
            raise MenufyDataError('unsupported_option_attributes')
        if any(k.startswith('on') for k in node.attrs):
            raise MenufyDataError('unsupported_inline_option_logic')
    containers = form.select('.hr-options')
    multi = form.select('.item-multiselects.hr-options')
    independent = form.select('.item-options.hr-options')
    if len(multi)>1 or len(independent)>1 or len(containers)!=len(multi)+len(independent):
        raise MenufyDataError('unsupported_option_structure')
    if any(n.get('data-free-balance')!='0' for n in containers):
        raise MenufyDataError('unsupported_modifier_credit')
    groups = form.select('.item-option-multiselect')
    if not containers and not sizes and item.get('has_upgrades') is True:
        raise MenufyDataError('option_inventory_missing')
    if (len(soup.select('.item-option-multiselect')) != len(groups)
            or len(soup.select('input,select,textarea')) != len(form.select('input,select,textarea'))):
        raise MenufyDataError('unsupported_option_structure')
    fieldset = None
    if multi:
        container=multi[0];fieldset=_one(container.select('fieldset'),'unsupported_option_structure')
        children=fieldset.find_all(recursive=False)
        if (not groups or len(container.select('.item-option-multiselect'))!=len(groups) or fieldset.parent is not container
                or len(children)!=len(groups)*2 or children[1::2]!=groups or any(n.name!='legend' for n in children[::2])):
            raise MenufyDataError('unsupported_option_structure')
    elif groups:
        raise MenufyDataError('missing_option_container')
    if len(form.select('fieldset'))!=len(containers):
        raise MenufyDataError('unsupported_option_structure')
    quantity = _one(form.select('input#quantity-input'), 'missing_quantity_control')
    if (quantity.get('type') != 'number' or quantity.get('name') != 'OrderItem.Quantity'
            or quantity.get('value') != '1' or quantity.get('data-qty') != '1'
            or quantity.get('min') != '1'):
        raise MenufyDataError('unsupported_quantity_state')
    maximum_quantity = _html_integer(quantity.get('max'), minimum=1)
    buttons = form.select('button')
    if (len(buttons) != 2 or {b.get('data-increment') for b in buttons} != {'-1', '1'}
            or any(b.get('type') != 'button' or 'quantity-inc' not in b.get('class', []) for b in buttons)
            or form.select('a')):
        raise MenufyDataError('unsupported_option_control')
    comments = _one(form.select('textarea'), 'unsupported_option_control')
    if comments.get('name') != 'OrderItem.Comments' or comments.get_text(strip=True):
        raise MenufyDataError('unsupported_option_control')
    if (len(form.select('select'))!=bool(sizes)
            or form.select('iframe,[hidden],[disabled],[aria-hidden="true"],[aria-disabled="true"],input[checked]')):
        raise MenufyDataError('unsupported_option_control')
    if any(re.search(r'(?:display:none|visibility:hidden)', re.sub(r'\s+', '', n.get('style') or '').lower())
           for c in containers for n in [c, *c.find_all(True)]):
        raise MenufyDataError('unsupported_conditional_options')
    normalized, choice_ids, handled = [], set(), {id(quantity)}
    for group in groups:
        _data(group, _GROUP_DATA)
        group_id = group.get('id', '')
        if not re.fullmatch(r'multiselect-[1-9][0-9]*', group_id):
            raise MenufyDataError('invalid_group_id')
        if group.find_parent(class_='item-option-multiselect') is not None:
            raise MenufyDataError('unsupported_nested_options')
        if group.parent is not fieldset:
            raise MenufyDataError('unsupported_option_structure')
        name = _clean(group.get('data-name'))
        legend = group.find_previous_sibling()
        if legend is None or legend.name != 'legend':
            raise MenufyDataError('missing_group_label')
        if not _clean(legend.get_text(' ', strip=True)).startswith(name):
            raise MenufyDataError('group_label_mismatch')
        error_id = 'multiselect-limit-' + group_id.removeprefix('multiselect-')
        if group.get('data-error-id') != error_id or len(legend.select(f'[id="{error_id}"]')) != 1:
            raise MenufyDataError('broken_group_reference')
        minimum, maximum = _html_integer(group.get('data-min')), _html_integer(group.get('data-max'))
        choices = group.select('input.item-option-multiselect-checkbox')
        if not choices or not 0 <= minimum <= maximum <= len(choices) or maximum == 0:
            raise MenufyDataError('unsupported_selection_limits')
        if name.startswith('Recommended') and name not in _UPSELL_HEADINGS:
            raise MenufyDataError('unverified_upsell_classification')
        normalized_choices = [_choice(choice,group_id,choice_ids,handled) for choice in choices]
        role = 'upsell' if name in _UPSELL_HEADINGS else 'modifier'
        normalized.append({'group_id': group_id, 'name': name, 'minimum': minimum, 'maximum': maximum,
                           'required': minimum > 0, 'role': role,
                           'role_basis': 'observed_heading' if role == 'upsell' else 'source_option_group',
                           'choices': normalized_choices})
    if independent:
        container=independent[0]
        field=_one(container.select('fieldset'),'unsupported_option_structure')
        legend=_one(field.find_all('legend',recursive=False),'missing_group_label')
        if field.parent is not container or legend.strong is None or _clean(legend.strong.get_text())!='Options':
            raise MenufyDataError('unsupported_option_structure')
        choices=container.select('.item-option-checkbox input[type="checkbox"]')
        if not choices:
            raise MenufyDataError('unsupported_option_structure')
        parsed=[_choice(c,'options',choice_ids,handled,independent=True) for c in choices]
        normalized.insert(0,{'group_id':'options','name':'Options','minimum':0,'maximum':len(parsed),'required':False,
            'role':'modifier','role_basis':'source_option_group','choices':parsed})
    if any(id(n) not in handled for n in form.select('input')):
        raise MenufyDataError('unsupported_option_control')
    if len(form.select('[data-price]')) != len(choice_ids):
        raise MenufyDataError('unhandled_option_pricing')
    result = {'location_id': location_id, 'item_id': item_id, 'section_id': category_id,
            'item_route': route, 'currency': 'USD', 'base_price_cents': base,
            'option_groups': [g for g in normalized if g['role'] == 'modifier'],
            'upsell_groups': [g for g in normalized if g['role'] == 'upsell'],
            'source_quantity': {'minimum': 1, 'maximum': maximum_quantity, 'value': 1},
            'source_pricing': {'hr_modcredit': form['data-hr-modcredit'], 'free_balance': '0'},
            'options_parsed': True}
    if sizes:
        result.update(size_choices=sizes,selected_size=selected_size)
    return result


def combine_size_states(initial, states):
    """Require exactly one independently parsed native state per declared size."""
    if not initial.get('size_choices'):
        if states:
            raise MenufyDataError('unexpected_size_states')
        return initial
    expected={s['size_id']:s for s in initial['size_choices']}
    found={}
    for state in states:
        selected=state.get('selected_size') or {}
        key=selected.get('size_id')
        if (key not in expected or key in found or selected!=expected[key]
                or state.get('size_choices')!=initial['size_choices']
                or any(state.get(k)!=initial[k] for k in ('location_id','item_id','section_id','item_route','currency','base_price_cents'))):
            raise MenufyDataError('size_state_binding_mismatch')
        found[key]=state
    if set(found)!=set(expected) or found[initial['selected_size']['size_id']]!=initial:
        raise MenufyDataError('incomplete_size_states')
    result=copy.deepcopy(initial)
    result['size_variants']=[{'size_id':key,'name':expected[key]['name'],'price_cents':expected[key]['price_cents'],
        'price_kind':'absolute',**{k:found[key][k] for k in ('option_groups','upsell_groups','source_pricing','source_quantity')}} for key in expected]
    # Options on a size-bearing product belong to the variant, not every size.
    result['option_groups']=[];result['upsell_groups']=[]
    result['default_size_id']=result.pop('selected_size')['size_id']
    return result
