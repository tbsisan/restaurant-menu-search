"""Pure parsing of EzOrderNow's category-nested bulk menu/options graph."""
from copy import deepcopy
import re
from ezordernow_contract import *

DAYS = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')
RULE_BASIS = 'observed_external_frontend_required_radio_checkbox_validator_v1'


def array(value, name):
    if not isinstance(value, list):
        raise EzOrderNowError('invalid_' + name)
    return value


def text(value):
    if not isinstance(value, str) or not value.strip():
        raise EzOrderNowError('invalid_name')
    return value.strip()


def optional_text(value):
    if value is not None and not isinstance(value, str):
        raise EzOrderNowError('invalid_description')
    return value


def integer(value, name, *, negative=False):
    if type(value) is not int or (not negative and value < 0):
        raise EzOrderNowError('invalid_' + name)
    return value


def flag(value):
    # Native required/default validation uses strict numeric ===1 comparisons.
    if type(value) is not int or value not in (0, 1):
        raise EzOrderNowError('unsupported_boolean')
    return bool(value)


def schedules(value):
    result = {}
    for day in DAYS:
        raw = value.get(day)
        intervals = strict_json(raw) if isinstance(raw, str) else raw
        if intervals is not None:
            for pair in array(intervals, 'schedule_intervals'):
                if not isinstance(pair, list) or len(pair) != 2 or any(not isinstance(t, str) or not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9])?', t) for t in pair):
                    raise EzOrderNowError('unsupported_schedule_interval')
        legacy = {k: value.get(day + '_' + k) for k in ('from', 'to')}
        if any(v is not None and (not isinstance(v, str) or not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9])?', v)) for v in legacy.values()):
            raise EzOrderNowError('unsupported_legacy_schedule')
        result[day] = {'raw': raw, 'intervals': intervals, 'legacy': legacy}
    return result


def group(raw, item_id, restaurant_id):
    if not isinstance(raw, dict):
        raise EzOrderNowError('invalid_option_group')
    gid = identifier(raw.get('id'))
    if identifier(raw.get('restaurant_id')) != restaurant_id:
        raise EzOrderNowError('group_restaurant_mismatch')
    pivot = raw.get('pivot')
    if not isinstance(pivot, dict) or identifier(pivot.get('menu_item_id')) != item_id or identifier(pivot.get('menu_option_label_id')) != gid:
        raise EzOrderNowError('broken_item_group_reference')
    kind = integer(raw.get('input_type'), 'input_type')
    required = flag(raw.get('is_required'))
    minimum = integer(raw.get('min_quantity'), 'minimum')
    limit = integer(raw.get('limit_quantity'), 'limit')
    status = integer(raw.get('status'), 'status')
    parent = raw.get('menu_option_id')
    parent = identifier(parent) if parent is not None else None
    reasons = []
    if kind not in (1, 2):
        reasons.append('unsupported_input_type')
    if status not in (0, 1):
        reasons.append('unverified_group_status')
    # Sushi Tendou uses modifier_type=1 with radio input_type=2. The loaded
    # renderer/validator uses input_type; retain the independent source metadata.
    if raw.get('modifier_type') not in (None, 1, 2):
        reasons.append('unverified_modifier_type')
    if parent:
        reasons.append('unverified_conditional_group')
    if kind == 1 and limit and minimum > limit:
        reasons.append('inconsistent_selection_limits')
    choices = []
    seen = set()
    for choice in array(raw.get('menu_options'), 'menu_options'):
        if not isinstance(choice, dict):
            raise EzOrderNowError('invalid_option_choice')
        cid = identifier(choice.get('id'))
        if cid in seen:
            raise EzOrderNowError('duplicate_choice_id')
        seen.add(cid)
        if identifier(choice.get('menu_option_label_id')) != gid:
            raise EzOrderNowError('broken_group_choice_reference')
        cost = integer(choice.get('price'), 'choice_price', negative=True)
        choice_status = integer(choice.get('status'), 'status')
        if cost < 0:
            reasons.append('unverified_negative_modifier_price')
        if choice_status not in (0, 1):
            reasons.append('unverified_choice_status')
        if choice.get('menu_option_labels') or choice.get('menu_options'):
            reasons.append('unsupported_nested_choice_schema')
        choices.append({'id': cid, 'name': text(choice.get('name')),
            'name_original': choice['name'], 'price_delta_cents': cost,
            'is_default': flag(choice.get('is_default')), 'status': choice_status,
            'sort_order': integer(choice.get('sort_order'), 'sort_order'),
            'parent_group_id': gid})
    if not choices and status == 1:
        reasons.append('empty_active_option_group')
    # Loaded native frontend validates required >=1 independently of min=0.
    # Radio always selects at most one; checkbox limit=0 skips numeric bounds.
    effective_min = max(int(required), minimum if kind == 1 and limit else 0)
    effective_max = 1 if kind == 2 else limit or None
    if effective_max is not None and effective_max < effective_min:
        reasons.append('inconsistent_effective_limits')
    active = sum(c['status'] == 1 for c in choices)
    if effective_min > active:
        reasons.append('insufficient_active_choices')
    return {'id': gid, 'name': text(raw.get('name')), 'description': optional_text(raw.get('description')),
        'status': status, 'required': required, 'input_type': kind,
        'min_select': effective_min, 'max_select': effective_max,
        'selection_basis': RULE_BASIS, 'parent_choice_id': parent,
        'raw_rules': {k: raw.get(k) for k in ('input_type', 'is_required', 'min_quantity',
            'limit_quantity', 'modifier_type', 'modifier_group_number', 'menu_option_id')},
        'pivot': deepcopy(pivot), 'choices': choices,
        'unsupported_reasons': sorted(set(reasons))}


def parse_catalog(raw, source_url, restaurant_id=None, merchant_id=None):
    if not isinstance(raw, dict) or raw.get('errors'):
        raise EzOrderNowError('source_application_error')
    url = canonical_url(source_url)
    rid, mid = identifier(raw.get('id')), identifier(raw.get('merchant_id'))
    if restaurant_id and rid != identifier(restaurant_id) or merchant_id and mid != identifier(merchant_id):
        raise EzOrderNowError('restaurant_identity_mismatch')
    custom = raw.get('restaurant_custom')
    if not isinstance(custom, dict) or str(custom.get('restaurant_id')) != rid or custom.get('url_name') != url.rsplit('/', 1)[1]:
        raise EzOrderNowError('storefront_identity_mismatch')
    try:
        ZoneInfo(raw['timezone'])
    except (KeyError, TypeError, ValueError):
        raise EzOrderNowError('unsupported_timezone') from None
    categories, items, cat_ids = [], {}, set()
    for category in array(raw.get('menu_categories'), 'menu_categories'):
        if not isinstance(category, dict):
            raise EzOrderNowError('invalid_category')
        catid = identifier(category.get('id'))
        if catid in cat_ids:
            raise EzOrderNowError('duplicate_category_id')
        cat_ids.add(catid)
        if identifier(category.get('restaurant_id')) != rid:
            raise EzOrderNowError('category_restaurant_mismatch')
        ids = []
        for item in array(category.get('menu_items'), 'nested_menu_items'):
            if not isinstance(item, dict):
                raise EzOrderNowError('invalid_item')
            pid = identifier(item.get('id'))
            if identifier(item.get('restaurant_id')) != rid or identifier(item.get('menu_category_id')) != catid:
                raise EzOrderNowError('broken_category_item_reference')
            if pid in ids:
                raise EzOrderNowError('duplicate_category_item')
            ids.append(pid)
            groups = [group(g, pid, rid) for g in array(item.get('menu_option_labels'), 'menu_option_labels')]
            gids = [g['id'] for g in groups]
            if len(gids) != len(set(gids)):
                raise EzOrderNowError('duplicate_item_group')
            choice_ids = {c['id'] for g in groups for c in g['choices']}
            if any(g['parent_choice_id'] and g['parent_choice_id'] not in choice_ids for g in groups):
                raise EzOrderNowError('broken_conditional_reference')
            reasons = sorted({r for g in groups for r in g['unsupported_reasons']})
            status = integer(item.get('status'), 'status')
            if status not in (0, 1):
                reasons.append('unverified_item_status')
            record = {'id': pid, 'name': text(item.get('name')), 'name_original': item['name'],
                'description': optional_text(item.get('description')), 'price_cents': integer(item.get('price'), 'price'),
                'currency': 'USD', 'status': status, 'quantity': integer(item.get('quantity'), 'quantity'),
                'sort_order': integer(item.get('sort_order'), 'sort_order'),
                'category_ids': [catid], 'option_groups': groups,
                'options_captured': not reasons, 'unsupported_reasons': reasons}
            if pid in items:
                old = {k: v for k, v in items[pid].items() if k != 'category_ids'}
                new = {k: v for k, v in record.items() if k != 'category_ids'}
                if old != new:
                    raise EzOrderNowError('conflicting_item_id')
                items[pid]['category_ids'].append(catid)
            else:
                items[pid] = record
        categories.append({'id': catid, 'name': text(category.get('name')),
            'description': optional_text(category.get('description')), 'status': integer(category.get('status'), 'status'),
            'is_visible_qr': flag(category.get('is_visible_qr')), 'declared_schedule': schedules(category),
            'sort_order': integer(category.get('sort_order'), 'sort_order'), 'item_ids': ids})
    if not items:
        raise EzOrderNowError('empty_inventory')
    root_ids = [identifier(i.get('id')) for i in array(raw.get('menu_items'), 'root_menu_items')]
    if root_ids:
        raise EzOrderNowError('unsupported_root_inventory_schema')
    features = [identifier(i.get('id')) for i in array(raw.get('feature_items', []), 'feature_items')]
    warnings = []
    if set(features) - set(items):
        warnings.append('unresolved_feature_references')
    if any(c['status'] not in (0, 1) for c in categories):
        warnings.append('unverified_category_status')
    restaurant = {'id': rid, 'merchant_id': mid, 'name': text(raw.get('restaurant_name')),
        'timezone': raw['timezone'], 'currency': 'USD', 'declared_schedule': schedules(raw),
        'type_of_service': integer(raw.get('type_of_service'), 'type_of_service'),
        'is_open': flag(raw.get('is_open')), 'is_break': flag(raw.get('is_break')),
        'enable_preorder': flag(raw.get('enable_preorder')), 'is_view_only': flag(raw.get('is_view_only')),
        'status': integer(raw.get('status'), 'status'), 'custom_domain': custom.get('domain')}
    parsed = {'source_schema': SCHEMA, 'parser': PARSER, 'source_url': url,
        'restaurant': restaurant, 'categories': categories, 'items': list(items.values()),
        'feature_item_ids': features, 'root_item_ids': root_ids, 'warnings': warnings}
    parsed['inventory_signature'] = digest(parsed)
    return parsed


def completion(catalog):
    items = catalog['items']
    good = [i['id'] for i in items if i['options_captured']]
    return {'acquisition_complete': True, 'inventory_products': len(items),
        'successful': len(good), 'pending_products': len(items) - len(good),
        'supported_item_ids': good, 'batch_complete': len(good) == len(items),
        'served_menu_complete': bool(items) and len(good) == len(items) and not catalog['warnings'],
        'restaurant_complete': False}


def observation_items(catalog):
    return [{'item_id': i['id'], 'category_ids': i['category_ids'],
        'fields': {k: i[k] for k in ('name', 'description', 'price_cents', 'status', 'quantity')}}
        for i in catalog['items']]
